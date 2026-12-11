import asyncio
import contextlib
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from types import TracebackType
from typing import Any, AsyncIterator, Callable
from weakref import WeakKeyDictionary

import anyio
from mcp.client.session import ClientSession, SamplingFnT
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import (
    AudioContent,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    PaginatedRequestParams,
    ResourceLink,
    TextContent,
    TextResourceContents,
)
from mcp.types import Tool as MCPTool
from typing_extensions import override

from inspect_ai._util._async import current_async_backend
from inspect_ai._util._json_rpc import (
    JSONRPCErrorMapper,
    JSONRPCParamsType,
    exception_for_rpc_response_error,
)
from inspect_ai._util.format import format_function_call
from inspect_ai._util.trace import trace_action
from inspect_ai.tool._tool import Tool, ToolError, ToolParsingError, ToolResult
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.tool._tool_params import ToolParams
from inspect_ai.util._json import resolve_schema_references

from ._compat import (
    MCP_READ_TIMEOUT_CODES,
    McpError,
    read_timeout_arg,
    result_is_error,
    result_next_cursor,
    streamablehttp_client,
    tool_input_schema,
)
from ._context import MCPServerContext
from ._sandbox import DEFAULT_SANDBOX_TIMEOUT, sandbox_client
from ._types import MCPServer
from .sampling import as_inspect_content_list, sampling_fn

logger = getLogger(__name__)


class _McpErrorMapper(JSONRPCErrorMapper):
    """Error mapper for MCP server JSON-RPC errors.

    MCP servers are opaque — we don't know what server-defined error codes they
    might use, so all errors are mapped to ToolError/ToolParsingError so they
    are fed back to the model rather than crashing the eval.

    This preserves the behavior from when the MCP path called
    exception_for_rpc_response_error with server_error_mapper=None.

    TODO: Consider whether MCP can share SandboxToolsErrorMapper instead.
    """

    @staticmethod
    def server_error(
        code: int, message: str, method: str, params: JSONRPCParamsType
    ) -> Exception:
        del code, method, params
        return ToolError(message)

    @staticmethod
    def invalid_params(
        message: str, method: str, params: JSONRPCParamsType
    ) -> Exception:
        del method, params
        return ToolParsingError(message)

    @staticmethod
    def internal_error(
        message: str, method: str, params: JSONRPCParamsType
    ) -> Exception:
        del method, params
        return ToolError(message)


def _current_task() -> object:
    """The running task object, for use as a weak registry key.

    anyio's `get_current_task()` returns a fresh `TaskInfo` per call whose hash
    derives from `id()`, making it neither a stable nor a weak key. The backend
    task objects are weak-referenceable and hashed by identity.
    """
    backend = current_async_backend()
    if backend == "trio":
        import trio.lowlevel

        return trio.lowlevel.current_task()
    elif backend == "asyncio":
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("MCP servers require a running asyncio task.")
        return task
    else:
        raise RuntimeError("MCP servers require a running async event loop.")


class MCPServerLocal(MCPServer):
    def __init__(
        self,
        client: Callable[[], MCPServerContext],
        *,
        name: str,
        events: bool,
        timeout: int | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._name = name
        self._events = events
        self._timeout = timeout
        self._task_sessions: WeakKeyDictionary[object, "MCPServerLocalSession"] = (
            WeakKeyDictionary()
        )

    @override
    async def __aenter__(self) -> MCPServer:
        return await self._task_session().__aenter__()

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self._task_session().__aexit__(exc_type, exc_val, exc_tb)

    @override
    async def tools(self) -> list[Tool]:
        return await self._task_session().tools()

    @override
    async def instructions(self) -> str | None:
        return await self._task_session().instructions()

    # create a separate MCPServer session per async task, keyed by the running
    # task OBJECT, rather than per sample. A handoff/subagent's turn, including
    # its own tools() resolution, runs in its own child task, so it gets a
    # fresh connection (empty state, for a stateful server) rather than the
    # parent's live session. That isolation is intentional (see CHANGELOG),
    # not a safety requirement: concurrent call_tool on one ClientSession is
    # safe in the mcp SDK.
    #
    # Keying by task id would be both stale and unbounded: anyio's
    # TaskInfo.id is id()-derived, so an id is reusable once its task is
    # collected, and a session created but never entered (a plain solver
    # eval only calls tools()) is never evicted. Weak keys make entries die
    # with their task instead.
    def _task_session(self) -> "MCPServerLocalSession":
        task = _current_task()
        session = self._task_sessions.get(task)
        if session is None:
            session = MCPServerLocalSession(
                self._client,
                name=self._name,
                events=self._events,
                timeout=self._timeout,
            )
            self._task_sessions[task] = session
        return session


@dataclass
class _Connection:
    """A connection held open by this session's entries in one task."""

    session: ClientSession
    exit_stack: AsyncExitStack
    refcount: int = 1
    tool_list: list[MCPTool] | None = None
    instructions: str | None = None


class MCPServerLocalSession(MCPServer):
    def __init__(
        self,
        client: Callable[[], MCPServerContext],
        *,
        name: str,
        events: bool,
        timeout: int | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._name = name
        self._events = events
        self._timeout = timeout
        # Set only once initialize() has succeeded, so tools called from
        # another task never see a connection that is still handshaking or
        # being torn down.
        self._conn: _Connection | None = None
        # Tools listed over a temporary connection while not entered, kept for
        # the life of this session. An open connection lists and caches its own
        # tools instead, so it never reads this.
        self._unconnected_tool_list: list[MCPTool] | None = None
        self._unconnected_instructions: str | None = None
        self._unconnected_instructions_loaded: bool = False
        self._last_instructions: str | None = None

    @override
    async def __aenter__(self) -> MCPServer:
        if self._conn is not None:
            self._conn.refcount += 1
        else:
            async with AsyncExitStack() as exit_stack:
                session = await self._connect(exit_stack)
                self._conn = _Connection(
                    session,
                    exit_stack.pop_all(),
                    instructions=self._last_instructions,
                )
        return self

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        conn = self._conn
        if conn is None:
            raise RuntimeError(
                f"MCP server '{self._name}' exited without a matching enter. "
                "An MCP connection must be entered and exited in the same task."
            )
        conn.refcount -= 1
        if conn.refcount == 0:
            self._conn = None
            with trace_action(logger, "MCPServer", f"disconnect ({self._name})"):
                await conn.exit_stack.aclose()

    @override
    async def tools(self) -> list[Tool]:
        conn = self._conn
        if conn is not None:
            if conn.tool_list is None:
                conn.tool_list = await self._list_tools(conn.session)
            mcp_tools = conn.tool_list
            instructions = conn.instructions
        else:
            if self._unconnected_tool_list is None:
                async with AsyncExitStack() as exit_stack:
                    session = await self._connect(exit_stack)
                    tool_list = await self._list_tools(session)
                self._unconnected_tool_list = tool_list
                self._unconnected_instructions = self._last_instructions
                self._unconnected_instructions_loaded = True
            mcp_tools = self._unconnected_tool_list
            instructions = self._unconnected_instructions

        tools: list[Tool] = []
        for mcp_tool in mcp_tools:
            tool = self._tool_def_from_mcp_tool(mcp_tool).as_tool()
            if instructions:
                setattr(tool, "_mcp_instructions", instructions)
            tools.append(tool)
        return tools

    @override
    async def instructions(self) -> str | None:
        conn = self._conn
        if conn is not None:
            return conn.instructions
        if not self._unconnected_instructions_loaded:
            async with AsyncExitStack() as exit_stack:
                await self._connect(exit_stack)
            self._unconnected_instructions = self._last_instructions
            self._unconnected_instructions_loaded = True
        return self._unconnected_instructions

    async def _list_tools(self, session: ClientSession) -> list[MCPTool]:
        """List every tool, following `tools/list` pagination to the last page."""
        with trace_action(logger, "MCPServer", f"list_tools {self._name}"):
            tools: list[MCPTool] = []
            seen_cursors: set[str] = set()
            cursor: str | None = None
            while True:
                result = await session.list_tools(
                    params=PaginatedRequestParams(cursor=cursor)
                    if cursor is not None
                    else None
                )
                tools.extend(result.tools)
                cursor = result_next_cursor(result)
                if cursor is None:
                    return tools
                if cursor in seen_cursors:
                    raise RuntimeError(
                        f"MCP server '{self._name}' repeated the tools/list "
                        f"cursor {cursor!r}, so its tool list cannot be read."
                    )
                seen_cursors.add(cursor)

    def _tool_def_from_mcp_tool(self, mcp_tool: MCPTool) -> ToolDef:
        async def execute(**kwargs: Any) -> ToolResult:
            # Tool-call timeouts (e.g. the sandbox MCP per-RPC timeout)
            # surface as TimeoutError, often wrapped in an ExceptionGroup
            # raised when the underlying task group exits its context
            # manager. Convert these to ToolError so the model is notified
            # rather than the exception reaching the top of the sample stack.
            try:
                async with self._client_session() as tool_session:
                    mcp_call = format_function_call(
                        mcp_tool.name, kwargs, width=sys.maxsize
                    )
                    with trace_action(
                        logger, "MCPServer", f"call_tool ({self._name}): {mcp_call}"
                    ):
                        try:
                            # Bound the wait on a tool response with the configured
                            # timeout. Without this, a lost/dropped transport response
                            # (e.g. the sandbox carrier exec times out at the OS level
                            # but its JSON-RPC error never wakes this await) deadlocks
                            # the call FOREVER, ignoring the per-RPC timeout entirely.
                            # On expiry `ClientSession` raises an McpError carrying
                            # a request-timeout code, which the handler below
                            # translates to a TimeoutError so the outer handler
                            # surfaces a ToolError — notifying the model rather than
                            # letting the sample hang until the working-time cap.
                            result = await tool_session.call_tool(
                                mcp_tool.name,
                                kwargs,
                                read_timeout_seconds=read_timeout_arg(self._timeout),
                            )
                            # mcp 2.x types call_tool as returning a union that
                            # includes input-required/claimed results, but those
                            # are raised (not returned) unless explicitly enabled
                            # via allow_input_required/allow_claimed.
                            if not isinstance(result, CallToolResult):
                                raise RuntimeError(
                                    f"Unexpected MCP call_tool result: {type(result)}"
                                )
                            if result_is_error(result):
                                raise ToolError(tool_result_as_text(result.content))
                        except McpError as e:
                            # A read_timeout_seconds expiry surfaces as an McpError
                            # carrying a request-timeout code. Re-raise it as a
                            # TimeoutError so the outer handler converts it to a
                            # ToolError; exception_for_rpc_response_error would
                            # otherwise map the unrecognized code to a RuntimeError
                            # that errors the sample instead of reaching the model.
                            if e.error.code in MCP_READ_TIMEOUT_CODES:
                                raise TimeoutError(e.error.message) from e
                            # Some errors that are raised via McpError (e.g. -32603)
                            # need to be converted to ToolError so that they make it
                            # back to the model.
                            raise exception_for_rpc_response_error(
                                e.error.code,
                                e.error.message,
                                mcp_tool.name,
                                kwargs,
                                error_mapper=_McpErrorMapper,
                            ) from e

                    return as_inspect_content_list(result.content)  # type: ignore[return-value,arg-type]
            except Exception as e:
                # dodge circular import
                from inspect_ai.model._call_tools import decisive_tool_exception

                # convert only when the timeout decides the failure, so it can't
                # hide a sibling defect, limit or termination
                if isinstance(decisive_tool_exception(e), TimeoutError):
                    raise ToolError(
                        f"Tool '{mcp_tool.name}' timed out before completing."
                    ) from e
                raise

        # get parameters (fill in missing ones)
        parameters = ToolParams.model_validate(
            resolve_schema_references(tool_input_schema(mcp_tool))
        )
        for name, param in parameters.properties.items():
            param.description = param.description or name

        return ToolDef(
            execute,
            name=mcp_tool.name,
            description=mcp_tool.description,
            parameters=parameters,
        )

    # if we have been entered as a context manager then return that session,
    # otherwise, create a brand new session from the client
    @contextlib.asynccontextmanager
    async def _client_session(self) -> AsyncIterator[ClientSession]:
        conn = self._conn
        if conn is not None:
            yield conn.session
        else:
            async with AsyncExitStack() as exit_stack:
                yield await self._connect(exit_stack)

    async def _connect(self, exit_stack: AsyncExitStack) -> ClientSession:
        """Open the transport and an initialized session on `exit_stack`."""
        with trace_action(logger, "MCPServer", f"create client ({self._name})"):
            read, write, *_ = await exit_stack.enter_async_context(self._client())
        with trace_action(logger, "MCPServer", f"create session ({self._name})"):
            session = await exit_stack.enter_async_context(
                ClientSession(read, write, sampling_callback=self._sampling_fn())
            )
        with trace_action(logger, "MCPServer", f"initialize session ({self._name})"):
            init_result = await session.initialize()
        self._last_instructions = init_result.instructions
        return session

    def _sampling_fn(self) -> SamplingFnT | None:
        from inspect_ai.model._model import active_model

        if self._events and active_model() is not None:
            return sampling_fn
        else:
            return None


def create_server_sse(
    *,
    name: str,
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 5,
    sse_read_timeout: float = 60 * 5,
) -> MCPServer:
    return MCPServerLocal(
        lambda: sse_client(url, headers, timeout, sse_read_timeout),
        name=name,
        events=True,
    )


def create_server_streamablehttp(
    *,
    name: str,
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 5,
    sse_read_timeout: float = 60 * 5,
) -> MCPServer:
    return MCPServerLocal(
        lambda: streamablehttp_client(url, headers, timeout, sse_read_timeout),
        name=name,
        events=True,
    )


@contextlib.asynccontextmanager
async def _stdio_client_forwarding_stderr(
    server_params: StdioServerParameters,
    name: str,
) -> AsyncIterator[Any]:
    r_fd, w_fd = os.pipe()
    w_file = os.fdopen(w_fd, "w", buffering=1, encoding="utf-8", errors="replace")
    r_file = os.fdopen(r_fd, "r", encoding="utf-8", errors="replace")
    mcp_logger = getLogger(f"inspect_ai.tool._mcp.{name}")

    async def _drain() -> None:
        try:
            async_r = anyio.wrap_file(r_file)
            async for line in async_r:
                stripped = line.rstrip("\r\n")
                if stripped:
                    mcp_logger.info(stripped)
        finally:
            r_file.close()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_drain)
        try:
            async with stdio_client(server_params, errlog=w_file) as streams:
                yield streams
        finally:
            w_file.close()


def create_server_stdio(
    *,
    name: str,
    command: str,
    args: list[str] | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> MCPServer:
    server_params = StdioServerParameters(
        command=command,
        args=args if args is not None else [],
        cwd=cwd,
        env=env,
    )
    return MCPServerLocal(
        lambda: _stdio_client_forwarding_stderr(server_params, name),
        name=name,
        events=True,
    )


def create_server_sandbox(
    *,
    name: str,
    command: str,
    args: list[str] | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    sandbox: str | None = None,
    timeout: int | None = None,
) -> MCPServer:
    # Normalize the default once so the in-sandbox transport timeout and the
    # host-side MCP read timeout share one effective value. Passing the raw
    # `None` through would leave the host read timeout unbounded (the transport
    # would still default internally), so a default `mcp_server_sandbox()` call
    # could deadlock if the transport response is lost.
    effective_timeout = timeout if timeout is not None else DEFAULT_SANDBOX_TIMEOUT
    # TODO: Confirm the lifetime concepts. By the time a request makes it to the
    # sandbox, it's going to need both a session id and a server "name".
    return MCPServerLocal(
        lambda: sandbox_client(
            StdioServerParameters(
                command=command,
                args=args if args is not None else [],
                cwd=cwd,
                env=env,
            ),
            sandbox_name=sandbox,
            timeout=effective_timeout,
        ),
        name=name,
        events=False,
        timeout=effective_timeout,
    )


def tool_result_as_text(
    content: list[
        TextContent | ImageContent | AudioContent | ResourceLink | EmbeddedResource
    ],
) -> str:
    content_list: list[str] = []
    for c in content:
        if isinstance(c, TextContent):
            content_list.append(c.text)
        elif isinstance(c, ImageContent):
            content_list.append("(base64 encoded image omitted)")
        elif isinstance(c, AudioContent):
            content_list.append("(base64 encoded audio omitted)")
        elif isinstance(c, ResourceLink):
            content_list.append(f"{c.description} ({c.uri})")
        elif isinstance(c.resource, TextResourceContents):
            content_list.append(c.resource.text)

    return "\n\n".join(content_list)
