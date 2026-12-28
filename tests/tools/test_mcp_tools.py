import contextlib
import importlib
import socket
import subprocess
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Any, AsyncIterator, Awaitable, Callable, cast
from uuid import uuid4

import anyio
import pytest
from test_helpers.utils import (
    skip_if_no_docker,
    skip_if_no_mcp_package,
    skip_if_no_openai,
)

from inspect_ai import Task, eval, task
from inspect_ai._util.environ import environ_var
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai.agent import react
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import ChatMessageTool, ContentText, get_model
from inspect_ai.solver import solver
from inspect_ai.tool import (
    MCPServer,
    Tool,
    ToolError,
    mcp_connection,
    mcp_server_stdio,
    mcp_tools,
)
from inspect_ai.tool._mcp.tools import MCPToolSourceLocal
from inspect_ai.tool._tool_call import ToolCallError
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.util import sandbox
from inspect_ai.util._limit import LimitExceededError

MCP_TEST_SERVER = str(Path(__file__).parent / "mcp_test_server.py")
MCP_PAGED_SERVER = str(Path(__file__).parent / "mcp_paged_server.py")


def _test_server() -> MCPServer:
    return mcp_server_stdio(command=sys.executable, args=[MCP_TEST_SERVER])


@skip_if_no_mcp_package
async def test_mcp_server_stdio():
    server = _test_server()
    async with mcp_connection(server):
        tools = await server.tools()
        tool_names = {ToolDef(t).name for t in tools}
        assert "echo" in tool_names
        assert "add" in tool_names
        assert "get_status" in tool_names
        assert "get_info" in tool_names


@skip_if_no_mcp_package
async def test_mcp_tool_call():
    server = _test_server()
    async with mcp_connection(server):
        tools = await server.tools()
        echo_tool = next(t for t in tools if ToolDef(t).name == "echo")
        result = await echo_tool(message="hello")
        assert isinstance(result, list)
        assert result[0].text == "hello"


@skip_if_no_mcp_package
async def test_mcp_filter():
    server = _test_server()
    filtered = mcp_tools(server, tools=["get_*"])
    async with mcp_connection(server):
        tools = await filtered.tools()
        tool_names = {ToolDef(t).name for t in tools}
        assert tool_names == {"get_status", "get_info"}


def _paged_server() -> MCPServer:
    return mcp_server_stdio(command=sys.executable, args=[MCP_PAGED_SERVER])


def _skip_unless_mcp_v2() -> None:
    from inspect_ai.tool._mcp._compat import MCP_V2

    if not MCP_V2:
        pytest.skip("the paged test server uses the mcp 2.x low-level server API")


@skip_if_no_mcp_package
@pytest.mark.parametrize("connected", [True, False])
async def test_mcp_tools_follow_pagination(connected: bool) -> None:
    """Tools on every page of `tools/list` are returned, not only the first."""
    _skip_unless_mcp_v2()
    server = _paged_server()
    expected = ["search", "fetch", "delete", "rename"]

    async with contextlib.AsyncExitStack() as stack:
        if connected:
            await stack.enter_async_context(mcp_connection(server))
        assert [ToolDef(t).name for t in await server.tools()] == expected
        assert [ToolDef(t).name for t in await mcp_tools(server).tools()] == expected


@skip_if_no_mcp_package
async def test_mcp_tool_from_later_page_can_be_called() -> None:
    _skip_unless_mcp_v2()
    server = _paged_server()
    async with mcp_connection(server):
        tools = await mcp_tools(server, tools=["rename"]).tools()
        assert [ToolDef(t).name for t in tools] == ["rename"]
        result = await tools[0]()
        assert isinstance(result, list)
        assert isinstance(result[0], ContentText)
        assert result[0].text == "called rename"


def _list_tools_result(names: list[str], next_cursor: str | None) -> Any:
    from mcp.types import ListToolsResult

    return ListToolsResult.model_validate(
        {
            "tools": [
                {"name": name, "description": name, "inputSchema": {"type": "object"}}
                for name in names
            ],
            "nextCursor": next_cursor,
        }
    )


class _PagedSession:
    """Stands in for `ClientSession.list_tools`, recording each requested cursor."""

    def __init__(self, pages: dict[str | None, tuple[list[str], str | None]]) -> None:
        self.pages = pages
        self.cursors: list[str | None] = []

    async def list_tools(self, *, params: Any = None) -> Any:
        cursor = params.cursor if params is not None else None
        self.cursors.append(cursor)
        return _list_tools_result(*self.pages[cursor])


def _local_session(name: str) -> Any:
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    def unused_client() -> Any:
        raise AssertionError("client should not be invoked in this test")

    return MCPServerLocalSession(unused_client, name=name, events=False)


@skip_if_no_mcp_package
@pytest.mark.parametrize(
    ("pages", "expected_tools", "expected_cursors"),
    [
        ({None: (["a", "b"], None)}, ["a", "b"], [None]),
        (
            {None: (["a"], ""), "": (["b"], "c2"), "c2": (["c"], None)},
            ["a", "b", "c"],
            [None, "", "c2"],
        ),
        (
            {None: (["a"], "c1"), "c1": ([], "c2"), "c2": (["b"], None)},
            ["a", "b"],
            [None, "c1", "c2"],
        ),
    ],
    ids=["single-page", "empty-cursor", "empty-middle-page"],
)
async def test_mcp_list_tools_requests_each_cursor_once(
    pages: dict[str | None, tuple[list[str], str | None]],
    expected_tools: list[str],
    expected_cursors: list[str | None],
) -> None:
    session = _PagedSession(pages)
    tools = await _local_session("paged")._list_tools(cast(Any, session))
    assert [tool.name for tool in tools] == expected_tools
    assert session.cursors == expected_cursors


@skip_if_no_mcp_package
@pytest.mark.parametrize("cursor", ["c1", ""])
async def test_mcp_list_tools_stops_on_repeated_cursor(cursor: str) -> None:
    session = _PagedSession({None: (["a"], cursor), cursor: (["b"], cursor)})
    with pytest.raises(
        RuntimeError, match=f"repeated the tools/list cursor {cursor!r}"
    ):
        await _local_session("looping")._list_tools(cast(Any, session))
    assert session.cursors == [None, cursor]


@skip_if_no_mcp_package
def test_mcp_tool_params_resolve_schema_refs() -> None:
    """Pydantic-model arguments reach the model with their full schema.

    The MCP SDK puts model-typed arguments in `$defs` and refers to them with
    `$ref`, which `ToolParams` has no fields for.
    """
    from mcp.types import Tool as MCPTool

    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    address = {
        "type": "object",
        "properties": {"street": {"type": "string"}, "city": {"type": "string"}},
        "required": ["street", "city"],
    }
    session = MCPServerLocalSession(_no_transport_client, name="refs", events=False)
    tool_def = session._tool_def_from_mcp_tool(
        MCPTool.model_validate(
            {
                "name": "ship",
                "inputSchema": {
                    "$defs": {"Address": address},
                    "type": "object",
                    "properties": {
                        "address": {"$ref": "#/$defs/Address"},
                        "alt": {
                            "anyOf": [{"$ref": "#/$defs/Address"}, {"type": "null"}],
                            "default": None,
                        },
                        "many": {
                            "type": "array",
                            "items": {"$ref": "#/$defs/Address"},
                        },
                    },
                    "required": ["address"],
                    "title": "shipArguments",
                },
            }
        )
    )

    params = tool_def.parameters.properties
    assert params["address"].model_dump(exclude_none=True) == address | {
        "description": "address"
    }
    alt = params["alt"].anyOf
    assert alt is not None
    assert alt[0].model_dump(exclude_none=True) == address
    assert alt[1].type == "null"
    items = params["many"].items
    assert items is not None
    assert items.model_dump(exclude_none=True) == address


def _flatten_exc(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for sub in exc.exceptions for leaf in _flatten_exc(sub)]
    return [exc]


def _make_simulated_mcp_client(
    on_tool_call: Callable[[Any], Any],
    *,
    unexpected_methods: list[str],
    on_initialize: Callable[[int], Awaitable[bool]] | None = None,
    received: list[tuple[int, str]] | None = None,
    on_list_tools: Callable[[int], Awaitable[None]] | None = None,
):
    """Build a fake MCP transport context manager.

    The writer responds to ``initialize`` with a valid handshake and to
    ``tools/list`` with one tool named ``connection_<n>``, delegates
    ``tools/call`` to ``on_tool_call`` (which returns a ``JSONRPCMessage`` to
    send back), accepts notifications, and records anything else into
    ``unexpected_methods`` (asserted by callers — raising from the writer
    task wraps the failure in an ExceptionGroup, which obscures the message).

    Each opened transport is a numbered connection, from 0. ``on_initialize``
    is awaited with that number before the handshake reply, and an error is
    sent instead when it returns False. ``on_list_tools`` is awaited with that
    number before the ``tools/list`` reply. ``received`` records every request
    and notification as ``(connection, method)``.
    """
    from anyio.streams.memory import (
        MemoryObjectReceiveStream,
        MemoryObjectSendStream,
    )
    from mcp.shared.message import SessionMessage
    from mcp.types import (
        INTERNAL_ERROR,
        ErrorData,
        Implementation,
        InitializeResult,
        JSONRPCError,
        JSONRPCNotification,
        JSONRPCRequest,
        JSONRPCResponse,
        ServerCapabilities,
    )

    from inspect_ai.tool._mcp._compat import jsonrpc_message, jsonrpc_message_root

    # mcp 2.x initialize accepts only handshake (pre-"modern") versions and
    # rejects LATEST_PROTOCOL_VERSION; 1.x has no LATEST_HANDSHAKE_VERSION
    protocol_version = (
        getattr(
            importlib.import_module("mcp.client.session"),
            "LATEST_HANDSHAKE_VERSION",
            None,
        )
        or importlib.import_module("mcp.types").LATEST_PROTOCOL_VERSION
    )

    connections = 0

    @contextlib.asynccontextmanager
    async def client() -> AsyncIterator[Any]:
        nonlocal connections
        connection = connections
        connections += 1
        read_stream_writer: MemoryObjectSendStream
        read_stream: MemoryObjectReceiveStream
        write_stream: MemoryObjectSendStream
        write_stream_reader: MemoryObjectReceiveStream

        read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
        write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

        async def stdin_writer() -> None:
            try:
                async with write_stream_reader:
                    async for message in write_stream_reader:
                        root = jsonrpc_message_root(message.message)
                        if received is not None and isinstance(
                            root, JSONRPCRequest | JSONRPCNotification
                        ):
                            received.append((connection, root.method))
                        if isinstance(root, JSONRPCRequest):
                            if root.method == "initialize":
                                if on_initialize is not None and not (
                                    await on_initialize(connection)
                                ):
                                    await read_stream_writer.send(
                                        SessionMessage(
                                            message=jsonrpc_message(
                                                JSONRPCError(
                                                    jsonrpc="2.0",
                                                    id=root.id,
                                                    error=ErrorData(
                                                        code=INTERNAL_ERROR,
                                                        message="initialize failed",
                                                    ),
                                                )
                                            )
                                        )
                                    )
                                    continue
                                # model_validate because keyword construction
                                # is version-specific (camelCase on 1.x,
                                # snake_case on 2.x); the camelCase spelling
                                # validates on both
                                init = InitializeResult.model_validate(
                                    {
                                        "protocolVersion": protocol_version,
                                        "capabilities": ServerCapabilities(),
                                        "serverInfo": Implementation(
                                            name="test", version="1"
                                        ),
                                    }
                                )
                                await read_stream_writer.send(
                                    SessionMessage(
                                        message=jsonrpc_message(
                                            JSONRPCResponse(
                                                jsonrpc="2.0",
                                                id=root.id,
                                                result=init.model_dump(
                                                    by_alias=True, exclude_none=True
                                                ),
                                            )
                                        )
                                    )
                                )
                            elif root.method == "tools/call":
                                await read_stream_writer.send(on_tool_call(root))
                            elif root.method == "tools/list":
                                if on_list_tools is not None:
                                    await on_list_tools(connection)
                                await read_stream_writer.send(
                                    SessionMessage(
                                        message=jsonrpc_message(
                                            JSONRPCResponse(
                                                jsonrpc="2.0",
                                                id=root.id,
                                                result={
                                                    "tools": [
                                                        _mcp_tool(
                                                            f"connection_{connection}"
                                                        ).model_dump(
                                                            by_alias=True,
                                                            exclude_none=True,
                                                        )
                                                    ]
                                                },
                                            )
                                        )
                                    )
                                )
                            else:
                                unexpected_methods.append(root.method)
                        elif isinstance(root, JSONRPCNotification):
                            pass
                        else:
                            unexpected_methods.append(
                                f"<message type {type(root).__name__}>"
                            )
            except anyio.ClosedResourceError:
                pass

        async with anyio.create_task_group() as tg:
            tg.start_soon(stdin_writer)
            yield read_stream, write_stream

    return client


@skip_if_no_mcp_package
async def test_mcp_tool_call_timeout_becomes_tool_error() -> None:
    """A sandbox-style transport timeout should surface as ToolError.

    Sandbox MCP must not raise TimeoutError from the writer task: that collapses
    the task group and the client sees CancelledError. Instead the writer sends
    a JSON-RPC error for the pending request (see ``sandbox_client``); the MCP
    client raises ``McpError``, which ``_local.py`` maps to ``ToolError``.

    Also asserts ``decisive_tool_exception()`` (used by ``_call_tools.py``)
    reduces the surrounding ExceptionGroup to the ToolError the model needs to see.
    """
    from mcp.shared.message import SessionMessage
    from mcp.types import (
        INTERNAL_ERROR,
        ErrorData,
        JSONRPCError,
    )
    from mcp.types import Tool as MCPTool

    from inspect_ai.model._call_tools import decisive_tool_exception
    from inspect_ai.tool._mcp._compat import jsonrpc_message
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    def on_tool_call(root: Any) -> SessionMessage:
        return SessionMessage(
            message=jsonrpc_message(
                JSONRPCError(
                    jsonrpc="2.0",
                    id=root.id,
                    error=ErrorData(
                        code=INTERNAL_ERROR,
                        message="simulated transport timeout",
                        data=None,
                    ),
                )
            )
        )

    unexpected: list[str] = []
    client = _make_simulated_mcp_client(on_tool_call, unexpected_methods=unexpected)

    session = MCPServerLocalSession(client, name="test-timeout", events=False)
    fake_tool = MCPTool.model_validate(
        {
            "name": "slow_tool",
            "description": "A tool that times out",
            "inputSchema": {"type": "object", "properties": {}},
        }
    )
    tool_def = session._tool_def_from_mcp_tool(fake_tool)

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await tool_def.tool()

    assert not unexpected, f"writer saw unexpected methods: {unexpected}"
    leaves = _flatten_exc(exc_info.value)
    assert any(
        isinstance(exc, ToolError) and "simulated transport timeout" in str(exc)
        for exc in leaves
    )

    # execute_tools reduces the group with decisive_tool_exception() before
    # classifying it; verify that path resolves to ToolError.
    assert isinstance(exc_info.value, Exception)
    unwrapped = decisive_tool_exception(exc_info.value)
    assert isinstance(unwrapped, ToolError)
    assert "simulated transport timeout" in str(unwrapped)


_MCP_GROUP_REPEATS = 50
"""Order-sensitive group cases repeat with fresh exceptions: a group's leaves
were once ordered by a set (object addresses), so one order could pass by
chance."""


class _RaisingSession:
    """An MCP client session whose `call_tool` raises fresh `leaves()`."""

    def __init__(self, leaves: Callable[[], list[Exception]] | Exception) -> None:
        self._leaves = leaves

    async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
        if isinstance(self._leaves, Exception):
            raise self._leaves
        raise ExceptionGroup("MCP task failures", self._leaves())


async def _execute_mcp_tool(
    leaves: Callable[[], list[Exception]] | Exception,
) -> Any:
    """Run an MCP tool whose session raises `leaves` through `execute_tools`.

    Returns the tool message, or the exception `execute_tools` raised.
    """
    from mcp.client.session import ClientSession
    from mcp.types import Tool as MCPTool

    from inspect_ai.log._transcript import Transcript, init_transcript
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._mcp._local import MCPServerLocalSession, _Connection
    from inspect_ai.tool._tool_call import ToolCall

    session = MCPServerLocalSession(_no_transport_client, name="grouped", events=False)
    session._conn = _Connection(
        cast(ClientSession, _RaisingSession(leaves)), contextlib.AsyncExitStack()
    )
    tool_def = session._tool_def_from_mcp_tool(
        MCPTool.model_validate(
            {
                "name": "flaky",
                "description": "Fail.",
                "inputSchema": {"type": "object", "properties": {}},
            }
        )
    )
    init_transcript(Transcript())
    call = ToolCall(id="call-1", function="flaky", arguments={})
    try:
        messages, _ = await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
        )
    except Exception as ex:
        return ex
    return messages[-1]


_MCP_TIMEOUT_ERROR = ToolCallError(
    "unknown", "Tool 'flaky' timed out before completing."
)


@skip_if_no_mcp_package
@pytest.mark.parametrize("grouped", [False, True], ids=["bare", "all-timeouts"])
async def test_mcp_timeout_becomes_a_timeout_tool_error(grouped: bool) -> None:
    """Control: a timeout alone (bare or grouped) is the model's timeout error."""
    leaves: Callable[[], list[Exception]] | Exception = (
        (lambda: [TimeoutError("slow"), TimeoutError("slower")])
        if grouped
        else TimeoutError("slow")
    )
    message = await _execute_mcp_tool(leaves)
    assert isinstance(message, ChatMessageTool)
    assert message.error == _MCP_TIMEOUT_ERROR


@skip_if_no_mcp_package
@pytest.mark.parametrize("timeout_first", [False, True])
@pytest.mark.parametrize(
    "sibling",
    [
        lambda: RuntimeError("fatal defect"),
        lambda: TerminateSampleError("stop"),
    ],
    ids=["fatal", "termination"],
)
async def test_mcp_timeout_does_not_hide_a_raising_sibling(
    timeout_first: bool, sibling: Callable[[], Exception]
) -> None:
    """A defect or termination beside a timeout is raised, not reported as the timeout."""
    expected = type(sibling())

    def leaves() -> list[Exception]:
        group = [TimeoutError("slow"), sibling()]
        return group if timeout_first else group[::-1]

    for _ in range(_MCP_GROUP_REPEATS):
        raised = await _execute_mcp_tool(leaves)
        assert isinstance(raised, expected)


@skip_if_no_mcp_package
@pytest.mark.parametrize("timeout_first", [False, True])
async def test_mcp_timeout_does_not_hide_a_limit(timeout_first: bool) -> None:
    """A limit beside a timeout is reported as the limit, as a bare limit is."""
    bare = await _execute_mcp_tool(LimitExceededError("token", value=1001, limit=1000))
    assert isinstance(bare, ChatMessageTool)
    assert bare.error is not None and bare.error.type == "limit"

    def leaves() -> list[Exception]:
        group: list[Exception] = [
            TimeoutError("slow"),
            LimitExceededError("token", value=1001, limit=1000),
        ]
        return group if timeout_first else group[::-1]

    for _ in range(_MCP_GROUP_REPEATS):
        message = await _execute_mcp_tool(leaves)
        assert isinstance(message, ChatMessageTool)
        assert message.error == bare.error


def _patch_sandbox_module(monkeypatch, exec_model_request_impl):
    """Patch the imports in `_sandbox` so `sandbox_client` runs without a real sandbox."""
    from inspect_ai.tool._mcp import _sandbox as sandbox_module

    class _FakeTransport:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    async def _fake_sandbox_with_injected_tools(*, sandbox_name: Any = None) -> Any:
        return SimpleNamespace(_tools_user=None, _tools_default_user=None)

    async def _fake_exec_scalar_request(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("method") == "mcp_launch_server":
            return 1
        return None

    async def _noop_exec_notification(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        sandbox_module,
        "sandbox_with_injected_tools",
        _fake_sandbox_with_injected_tools,
    )
    monkeypatch.setattr(sandbox_module, "SandboxJSONRPCTransport", _FakeTransport)
    monkeypatch.setattr(
        sandbox_module, "exec_scalar_request", _fake_exec_scalar_request
    )
    monkeypatch.setattr(sandbox_module, "exec_model_request", exec_model_request_impl)
    monkeypatch.setattr(sandbox_module, "exec_notification", _noop_exec_notification)
    return sandbox_module


async def _drive_sandbox_request(sandbox_module):
    """Send one tools/call request through `sandbox_client` and return the response."""
    from mcp import StdioServerParameters
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCRequest

    from inspect_ai.tool._mcp._compat import jsonrpc_message

    server_params = StdioServerParameters(command="fake")
    async with sandbox_module.sandbox_client(server_params) as (
        read_stream,
        write_stream,
    ):
        await write_stream.send(
            SessionMessage(
                message=jsonrpc_message(
                    JSONRPCRequest(jsonrpc="2.0", id=42, method="tools/call", params={})
                )
            )
        )
        response_msg = await read_stream.receive()
        # Close write_stream so the writer task can exit; ClientSession would
        # normally do this on shutdown.
        await write_stream.aclose()
    return response_msg


@skip_if_no_mcp_package
async def test_sandbox_writer_synthesizes_jsonrpc_error_for_non_timeout(monkeypatch):
    """Non-TimeoutError exceptions from ``exec_model_request`` also synthesize errors.

    Any exception from ``exec_model_request`` (not just TimeoutError) must be
    converted to a JSON-RPC error response, so the MCP client sees a normal
    error rather than CancelledError from a collapsed task group.
    """
    from mcp.types import INTERNAL_ERROR, JSONRPCError

    from inspect_ai.tool._mcp._compat import jsonrpc_message_root

    async def _raising_exec_model_request(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    sandbox_module = _patch_sandbox_module(monkeypatch, _raising_exec_model_request)
    response_msg = await _drive_sandbox_request(sandbox_module)

    root = jsonrpc_message_root(response_msg.message)
    assert isinstance(root, JSONRPCError)
    assert root.id == 42
    assert root.error.code == INTERNAL_ERROR
    assert "RuntimeError" in root.error.message
    assert "boom" in root.error.message


@skip_if_no_mcp_package
async def test_sandbox_writer_uses_friendly_message_for_timeout(monkeypatch):
    """TimeoutError gets the friendlier 'timed out' wording the model expects."""
    from mcp.types import INTERNAL_ERROR, JSONRPCError

    from inspect_ai.tool._mcp._compat import jsonrpc_message_root

    async def _timeout_exec_model_request(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("transport deadline exceeded")

    sandbox_module = _patch_sandbox_module(monkeypatch, _timeout_exec_model_request)
    response_msg = await _drive_sandbox_request(sandbox_module)

    root = jsonrpc_message_root(response_msg.message)
    assert isinstance(root, JSONRPCError)
    assert root.id == 42
    assert root.error.code == INTERNAL_ERROR
    assert root.error.message == "MCP request timed out before completing."


@skip_if_no_mcp_package
async def test_sandbox_writer_logs_warning_when_notification_fails(monkeypatch):
    """A failed notification is logged and dropped, never collapsing the writer.

    Notifications have no JSON-RPC id to respond on; the writer must log and
    continue rather than letting the exception escape the task.
    """
    from mcp import StdioServerParameters
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    from inspect_ai.tool._mcp import _sandbox as sandbox_module
    from inspect_ai.tool._mcp._compat import jsonrpc_message

    class _FakeTransport:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    async def _fake_sandbox_with_injected_tools(*, sandbox_name: Any = None) -> Any:
        return SimpleNamespace(_tools_user=None, _tools_default_user=None)

    async def _fake_exec_scalar_request(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("method") == "mcp_launch_server":
            return 1
        return None

    notification_called = anyio.Event()

    async def _raising_exec_notification(*args: Any, **kwargs: Any) -> None:
        notification_called.set()
        raise TimeoutError("notify timeout")

    captured = []

    def _capture_warning(msg: str, *args: Any, **kwargs: Any) -> None:
        captured.append(msg % args if args else msg)

    monkeypatch.setattr(
        sandbox_module,
        "sandbox_with_injected_tools",
        _fake_sandbox_with_injected_tools,
    )
    monkeypatch.setattr(sandbox_module, "SandboxJSONRPCTransport", _FakeTransport)
    monkeypatch.setattr(
        sandbox_module, "exec_scalar_request", _fake_exec_scalar_request
    )
    monkeypatch.setattr(sandbox_module, "exec_notification", _raising_exec_notification)
    monkeypatch.setattr(sandbox_module.logger, "warning", _capture_warning)

    server_params = StdioServerParameters(command="fake")
    async with sandbox_module.sandbox_client(server_params) as (
        read_stream,
        write_stream,
    ):
        await write_stream.send(
            SessionMessage(
                message=jsonrpc_message(
                    JSONRPCNotification(
                        jsonrpc="2.0", method="notifications/initialized"
                    )
                )
            )
        )
        with anyio.fail_after(2):
            await notification_called.wait()
        # Close write_stream so the writer task can exit; ClientSession would
        # normally do this on shutdown.
        await write_stream.aclose()

    assert len(captured) == 1
    assert "notification dropped" in captured[0]
    assert "TimeoutError" in captured[0]
    assert "notify timeout" in captured[0]


@skip_if_no_mcp_package
async def test_sandbox_client_runs_cli_as_tools_user_and_sends_default_user(
    monkeypatch,
):
    from mcp import StdioServerParameters

    from inspect_ai.tool._mcp import _sandbox as sandbox_module
    from inspect_ai.util._sandbox.environment import SandboxDefaultUser

    default_user = SandboxDefaultUser(uid=1111, gid=1111, groups=[1111], home="/h")
    calls: list[dict[str, Any]] = []

    async def _fake_sandbox_with_injected_tools(*, sandbox_name: Any = None) -> Any:
        return SimpleNamespace(_tools_user="root", _tools_default_user=default_user)

    async def _recording_exec_scalar_request(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(
        sandbox_module, "sandbox_with_injected_tools", _fake_sandbox_with_injected_tools
    )
    monkeypatch.setattr(sandbox_module, "SandboxJSONRPCTransport", lambda *a, **k: None)
    monkeypatch.setattr(
        sandbox_module, "exec_scalar_request", _recording_exec_scalar_request
    )

    async with sandbox_module.sandbox_client(StdioServerParameters(command="fake")) as (
        _read_stream,
        write_stream,
    ):
        await write_stream.aclose()

    launch, kill = calls
    assert launch["method"] == "mcp_launch_server"
    assert launch["params"]["user"] == default_user._asdict()
    assert [c["user"] for c in (launch, kill)] == ["root", "root"]


@skip_if_no_mcp_package
async def test_sandbox_kill_failure_does_not_propagate(monkeypatch):
    """A failing `mcp_kill_server` during teardown must be swallowed, not raised.

    The kill RPC runs inside the `sandbox_client` task-group teardown. If it
    raises (e.g. broken/slow transport), the exception corrupts cancel-scope
    unwinding and surfaces as an inscrutable "Attempted to exit a cancel scope
    ..." RuntimeError that masks the real failure. Teardown must be best-effort.
    """
    from mcp import StdioServerParameters

    async def _fake_exec_scalar_request(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("method") == "mcp_launch_server":
            return 1
        if kwargs.get("method") == "mcp_kill_server":
            raise RuntimeError("simulated kill failure")
        return None

    sandbox_module = _patch_sandbox_module(monkeypatch, _fake_exec_scalar_request)
    monkeypatch.setattr(
        sandbox_module, "exec_scalar_request", _fake_exec_scalar_request
    )

    server_params = StdioServerParameters(command="fake")
    # Entering and exiting must complete cleanly despite the failing kill.
    async with sandbox_module.sandbox_client(server_params) as (
        read_stream,
        write_stream,
    ):
        await write_stream.aclose()


@skip_if_no_mcp_package
async def test_mcp_connection_refcount():
    server = _test_server()

    # First entry — opens connection
    async with mcp_connection(server):
        tools = await server.tools()
        assert len(tools) > 0

        # Nested entry — reuses connection via refcount
        async with mcp_connection(server):
            tools_inner = await server.tools()
            assert len(tools_inner) > 0

        # After inner exit — connection still alive (refcount > 0)
        tools_after = await server.tools()
        assert len(tools_after) > 0

    # After outer exit — connection closed. Re-entering should work.
    async with mcp_connection(server):
        tools_reopen = await server.tools()
        assert len(tools_reopen) > 0


def _answer_tool_call(root: Any) -> Any:
    """Answer a tool call with an error naming who answered it.

    An error result avoids the `tools/list` that mcp sends to validate a
    successful result, which would add a request to the transport's log.
    """
    from mcp.shared.message import SessionMessage
    from mcp.types import INTERNAL_ERROR, ErrorData, JSONRPCError

    from inspect_ai.tool._mcp._compat import jsonrpc_message

    return SessionMessage(
        message=jsonrpc_message(
            JSONRPCError(
                jsonrpc="2.0",
                id=root.id,
                error=ErrorData(code=INTERNAL_ERROR, message="answered"),
            )
        )
    )


def _mcp_tool(name: str) -> Any:
    from mcp.types import Tool as MCPTool

    return MCPTool.model_validate(
        {
            "name": name,
            "description": name,
            "inputSchema": {"type": "object", "properties": {}},
        }
    )


@skip_if_no_mcp_package
@pytest.mark.parametrize("initialize_succeeds", [True, False])
async def test_mcp_tool_call_during_connect_opens_its_own_connection(
    initialize_succeeds: bool,
) -> None:
    """A tool call must not use a connection whose handshake hasn't finished.

    Tools close over their session, so another task can call one while the
    task that owns the session is still connecting it. That call must see the
    session as not connected and open its own connection, rather than send
    ahead of the handshake or fail when a failed handshake closes the
    connection under it.
    """
    from inspect_ai.model._call_tools import decisive_tool_exception
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    initializing = anyio.Event()
    release = anyio.Event()

    async def on_initialize(connection: int) -> bool:
        if connection > 0:
            return True
        initializing.set()
        await release.wait()
        return initialize_succeeds

    unexpected: list[str] = []
    received: list[tuple[int, str]] = []
    client = _make_simulated_mcp_client(
        _answer_tool_call,
        unexpected_methods=unexpected,
        on_initialize=on_initialize,
        received=received,
    )
    session = MCPServerLocalSession(client, name="connecting", events=False)
    tool = session._tool_def_from_mcp_tool(_mcp_tool("probe"))
    connect_errors: list[Exception] = []
    call_errors: list[Exception] = []

    async def connect() -> None:
        try:
            async with session:
                pass
        except Exception as ex:
            connect_errors.append(ex)

    async def call() -> None:
        await initializing.wait()
        try:
            # a call queued on the held handshake never returns
            with anyio.fail_after(5):
                await tool.tool()
        except Exception as ex:
            call_errors.append(ex)
        finally:
            release.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(connect)
        tg.start_soon(call)

    assert not unexpected, f"writer saw unexpected methods: {unexpected}"
    assert len(call_errors) == 1
    error = decisive_tool_exception(call_errors[0])
    assert isinstance(error, ToolError), repr(call_errors[0])
    assert "answered" in str(error)
    assert (0, "tools/call") not in received, received
    assert (1, "tools/call") in received, received
    assert bool(connect_errors) is not initialize_succeeds


@skip_if_no_mcp_package
@pytest.mark.parametrize("outcome", ["error", "cancel"])
async def test_mcp_failed_connect_closes_transport_and_allows_retry(
    outcome: str,
) -> None:
    """A connect that fails or is cancelled during the handshake is undone.

    Its transport is closed, and the next entry opens a fresh connection
    rather than adopting the half-built one.
    """
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    initializing = anyio.Event()

    async def on_initialize(connection: int) -> bool:
        if connection > 0:
            return True
        initializing.set()
        if outcome == "cancel":
            await anyio.sleep_forever()
        return False

    simulated = _make_simulated_mcp_client(
        _answer_tool_call, unexpected_methods=[], on_initialize=on_initialize
    )
    opened = 0
    closed = 0

    @contextlib.asynccontextmanager
    async def client() -> AsyncIterator[Any]:
        nonlocal opened, closed
        opened += 1
        try:
            async with simulated() as streams:
                yield streams
        finally:
            closed += 1

    session = MCPServerLocalSession(client, name="failing", events=False)

    if outcome == "cancel":
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:

                async def cancel_when_initializing() -> None:
                    await initializing.wait()
                    scope.cancel()

                tg.start_soon(cancel_when_initializing)
                await session.__aenter__()
        assert scope.cancelled_caught
    else:
        with pytest.raises(Exception):
            await session.__aenter__()

    assert (opened, closed) == (1, 1)

    async with session:
        assert (opened, closed) == (2, 1)
    assert (opened, closed) == (2, 2)


@skip_if_no_mcp_package
async def test_mcp_tool_use_during_disconnect_opens_its_own_connection() -> None:
    """Tool use while a connection closes neither rides it nor outlives it.

    A tool call from another task during teardown must open its own
    connection rather than use the closing one. A `tools()` call through the
    session returned by `async with` lists over a temporary connection, and
    the next connection must still list its own tools.
    """
    from inspect_ai.model._call_tools import decisive_tool_exception
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    closing = anyio.Event()
    release = anyio.Event()
    unexpected: list[str] = []
    received: list[tuple[int, str]] = []
    simulated = _make_simulated_mcp_client(
        _answer_tool_call, unexpected_methods=unexpected, received=received
    )
    opened = 0

    @contextlib.asynccontextmanager
    async def client() -> AsyncIterator[Any]:
        nonlocal opened
        connection = opened
        opened += 1
        async with simulated() as streams:
            try:
                yield streams
            finally:
                if connection == 0:
                    closing.set()
                    await release.wait()

    session = MCPServerLocalSession(client, name="closing", events=False)
    tool = session._tool_def_from_mcp_tool(_mcp_tool("probe"))
    connected: list[MCPServer] = []
    call_errors: list[Exception] = []

    async def owner() -> None:
        async with session as server:
            connected.append(server)

    async def use_during_teardown() -> None:
        await closing.wait()
        try:
            with anyio.fail_after(5):
                try:
                    await tool.tool()
                except Exception as ex:
                    call_errors.append(ex)
                await connected[0].tools()
        finally:
            release.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(owner)
        tg.start_soon(use_during_teardown)

    assert not unexpected, f"writer saw unexpected methods: {unexpected}"
    assert len(call_errors) == 1
    error = decisive_tool_exception(call_errors[0])
    assert isinstance(error, ToolError), repr(call_errors[0])
    assert "answered" in str(error)
    assert (0, "tools/call") not in received, received
    with anyio.fail_after(5):
        async with session:
            # connections 1 and 2 were the temporary call and listing
            assert [ToolDef(t).name for t in await session.tools()] == ["connection_3"]


@skip_if_no_mcp_package
@pytest.mark.parametrize("returns", ["before_reconnect", "after_reconnect"])
async def test_mcp_tool_list_from_ended_connection_is_not_cached(
    returns: str,
) -> None:
    """A tool listing that outlives the connection it started under isn't cached.

    A `tools()` call during teardown lists over a temporary connection. Whether
    that listing returns before the owner reconnects or after it has
    reconnected and listed, the new connection must list its own tools.
    """
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    closing = anyio.Event()
    release = anyio.Event()
    listing = anyio.Event()
    finish_listing = anyio.Event()
    listed = anyio.Event()

    async def hold_temporary_listing(connection: int) -> None:
        if connection == 1:
            listing.set()
            await finish_listing.wait()

    unexpected: list[str] = []
    simulated = _make_simulated_mcp_client(
        _answer_tool_call,
        unexpected_methods=unexpected,
        on_list_tools=hold_temporary_listing,
    )
    opened = 0

    @contextlib.asynccontextmanager
    async def client() -> AsyncIterator[Any]:
        nonlocal opened
        connection = opened
        opened += 1
        async with simulated() as streams:
            try:
                yield streams
            finally:
                if connection == 0:
                    closing.set()
                    await release.wait()

    session = MCPServerLocalSession(client, name="late-listing", events=False)
    connected: list[MCPServer] = []
    tool_names: list[list[str]] = []

    async def finish_temporary_listing() -> None:
        finish_listing.set()
        await listed.wait()

    async def owner() -> None:
        async with session as server:
            connected.append(server)
        if returns == "before_reconnect":
            await finish_temporary_listing()
        async with session:
            tool_names.append([ToolDef(t).name for t in await session.tools()])
            if returns == "after_reconnect":
                await finish_temporary_listing()
            tool_names.append([ToolDef(t).name for t in await session.tools()])

    async def list_during_teardown() -> None:
        await closing.wait()
        await connected[0].tools()
        listed.set()

    async def release_teardown_once_listing() -> None:
        await listing.wait()
        release.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(owner)
            tg.start_soon(list_during_teardown)
            tg.start_soon(release_teardown_once_listing)

    assert not unexpected, f"writer saw unexpected methods: {unexpected}"
    assert tool_names == [["connection_2"], ["connection_2"]]


@skip_if_no_mcp_package
@pytest.mark.parametrize("returns", ["before_handshake", "after_owner_lists"])
async def test_mcp_tool_list_spanning_connect_is_not_cached(returns: str) -> None:
    """A connection lists its own tools, whatever a listing during connect does.

    A consumer holding the server from an earlier `async with` can call
    `tools()` while the owner reconnects. That listing runs over a temporary
    connection. Whether it returns before the owner's handshake completes or
    after the owner has listed, the open connection must serve its own tools.
    """
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    connecting = anyio.Event()
    finish_connect = anyio.Event()
    listing = anyio.Event()
    finish_listing = anyio.Event()
    listed = anyio.Event()

    async def hold_owner_handshake(connection: int) -> bool:
        if connection == 0:
            connecting.set()
            await finish_connect.wait()
        return True

    async def hold_temporary_listing(connection: int) -> None:
        if connection == 1 and returns == "after_owner_lists":
            listing.set()
            await finish_listing.wait()

    unexpected: list[str] = []
    client = _make_simulated_mcp_client(
        _answer_tool_call,
        unexpected_methods=unexpected,
        on_initialize=hold_owner_handshake,
        on_list_tools=hold_temporary_listing,
    )
    session = MCPServerLocalSession(client, name="early-listing", events=False)
    tool_names: list[list[str]] = []

    async def owner() -> None:
        async with session:
            tool_names.append([ToolDef(t).name for t in await session.tools()])
            if returns == "after_owner_lists":
                finish_listing.set()
                await listed.wait()
            tool_names.append([ToolDef(t).name for t in await session.tools()])

    async def list_during_connect() -> None:
        await connecting.wait()
        await session.tools()
        listed.set()

    async def finish_connect_once_listing_runs() -> None:
        await (listing if returns == "after_owner_lists" else listed).wait()
        finish_connect.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(owner)
            tg.start_soon(list_during_connect)
            tg.start_soon(finish_connect_once_listing_runs)

    assert not unexpected, f"writer saw unexpected methods: {unexpected}"
    assert tool_names == [["connection_0"], ["connection_0"]]


@skip_if_no_mcp_package
async def test_mcp_tools_listed_once_per_connection() -> None:
    """An open connection, and a session that is not entered, list once.

    `resolve_tools()` calls `tools()` on every generate, so a server that is
    never entered would otherwise connect and list on every turn. The
    unentered list is kept across a connection, which never reads it.
    """
    from inspect_ai.tool._mcp._local import MCPServerLocalSession

    unexpected: list[str] = []
    received: list[tuple[int, str]] = []
    client = _make_simulated_mcp_client(
        _answer_tool_call, unexpected_methods=unexpected, received=received
    )
    session = MCPServerLocalSession(client, name="listed-once", events=False)

    with anyio.fail_after(5):
        for _ in range(2):
            assert [ToolDef(t).name for t in await session.tools()] == ["connection_0"]
        async with session:
            for _ in range(2):
                assert [ToolDef(t).name for t in await session.tools()] == [
                    "connection_1"
                ]
        assert [ToolDef(t).name for t in await session.tools()] == ["connection_0"]

    assert not unexpected, f"writer saw unexpected methods: {unexpected}"
    assert [r for r in received if r[1] == "tools/list"] == [
        (0, "tools/list"),
        (1, "tools/list"),
    ]


@skip_if_no_mcp_package
async def test_mcp_exit_from_another_task_raises() -> None:
    """Exiting from a task that didn't enter must fail, even under `python -O`.

    Connections are per task, so the exiting task has no connection to
    close. Failing silently would drive its own refcount negative and hide
    that the entering task's connection was never closed.
    """
    from inspect_ai.tool._mcp._local import MCPServerLocal

    client = _make_simulated_mcp_client(_answer_tool_call, unexpected_methods=[])
    server = MCPServerLocal(client, name=f"cross-task-{uuid4()}", events=False)
    entered = anyio.Event()
    checked = anyio.Event()

    async def owner() -> None:
        async with server:
            entered.set()
            await checked.wait()

    async def other() -> None:
        await entered.wait()
        try:
            with pytest.raises(RuntimeError, match="same task"):
                await server.__aexit__(None, None, None)
        finally:
            checked.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(owner)
        tg.start_soon(other)


class _FakeToolServer(MCPServer):
    """Minimal MCPServer stand-in for exercising MCPToolSourceLocal.tools()."""

    def __init__(self) -> None:
        self.calls = 0

    async def tools(self) -> list[Tool]:
        self.calls += 1
        marker = self.calls

        async def tool_a() -> int:
            return marker

        return [tool_a]

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None


def _no_transport_client() -> Any:
    raise AssertionError("these tests must not open a transport")


async def test_mcp_tools_never_caches() -> None:
    """MCPToolSourceLocal must always delegate to the server, never cache.

    A cached list here is exactly the bug this class exists to prevent: it
    would hand one caller's tools (bound to another caller's session) to a
    later caller instead of re-resolving through the server.
    """
    server = _FakeToolServer()
    source = MCPToolSourceLocal(server, "all")
    seen: list[str] = []

    async def resolve_and_call() -> None:
        tools = await source.tools()
        seen.append(str(await tools[0]()))

    await resolve_and_call()
    await resolve_and_call()
    await resolve_and_call()

    assert server.calls == 3, (
        f"expected one resolution per call, got {server.calls}; a cached "
        "list can serve a stale caller's tools to a new one"
    )
    assert seen == ["1", "2", "3"], (
        "each call must get a fresh tool bound to that call's own resolution"
    )


@skip_if_no_mcp_package
async def test_mcp_task_session_reused_after_close() -> None:
    """A closed session stays registered and is reused, not replaced.

    With no outer cache to invalidate, there is no need to force a new
    session object into existence for the same task: the existing object
    safely reopens its connection on the next __aenter__ (see
    MCPServerLocalSession.__aenter__).
    """
    from inspect_ai.tool._mcp._local import MCPServerLocal

    client = _make_simulated_mcp_client(_answer_tool_call, unexpected_methods=[])
    server = MCPServerLocal(client, name=f"reuse-{uuid4()}", events=False)

    async with server:
        s1 = server._task_session()
    s2 = server._task_session()
    async with server:
        assert server._task_session() is s1
    assert s2 is s1, "closing a session should not force a new object for the same task"


@skip_if_no_mcp_package
async def test_mcp_task_session_dies_with_its_task() -> None:
    """A session its task never entered must not outlive that task.

    Only `mcp_connection()` enters a server, so a plain solver eval that just
    calls `tools()` never triggers the refcount-triggered close in
    `__aexit__`. Keying the registry by the task object is what releases
    those sessions.
    """
    from inspect_ai.tool._mcp._local import MCPServerLocal

    server = MCPServerLocal(_no_transport_client, name=f"weak-{uuid4()}", events=False)
    session_refs: list[weakref.ref[Any]] = []

    async def never_entered() -> None:
        session_refs.append(weakref.ref(server._task_session()))

    async with anyio.create_task_group() as tg:
        tg.start_soon(never_entered)

    # no gc.collect(): nothing else references the session, so dropping the
    # dead task's registry entry releases it by refcount
    assert session_refs[0]() is None, (
        "a session that was created but never entered outlived its task"
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@skip_if_no_mcp_package
async def test_mcp_server_http_roundtrip():
    """Round trip through the streamable-HTTP compat shim against a live server.

    Exercises the installed major's branch of `_compat.streamablehttp_client`;
    the 2.x branch resolves `create_mcp_http_client` / `streamable_http_client`
    / `httpx2` dynamically (invisible to mypy), so only a live connection can
    catch a wrong name or module location.
    """
    from inspect_ai.tool import mcp_server_http

    port = _free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            MCP_TEST_SERVER,
            "--transport",
            "streamable-http",
            "--port",
            str(port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with anyio.fail_after(30):
            while True:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    assert process.poll() is None, "MCP HTTP server exited early"
                    await anyio.sleep(0.1)

        server = mcp_server_http(url=f"http://127.0.0.1:{port}/mcp")
        async with mcp_connection(server):
            tools = await server.tools()
            tool_names = {ToolDef(t).name for t in tools}
            assert "echo" in tool_names
            echo_tool = next(t for t in tools if ToolDef(t).name == "echo")
            result = await echo_tool(message="hello")
            assert isinstance(result, list)
            assert result[0].text == "hello"
    finally:
        process.terminate()
        process.wait(timeout=10)


# to run this test:
# - git clone https://github.com/modelcontextprotocol/python-sdk
# - pip install python-sdk/examples/servers/simple-tool/
# - mcp-simple-tool --transport sse --port 8000
# - comment out the skip decorator below


@pytest.mark.skip
async def test_mcp_server_sse():
    from inspect_ai.tool import mcp_server_sse

    server = mcp_server_sse(url="http://localhost:8000/sse")

    _, output = await get_model("openai/gpt-4o").generate_loop(
        "Use the fetch tool to read the website at https://example.com/, then please tell me what is there.",
        tools=server,
    )
    assert "example.com" in output.completion


# to run this test
# - git clone https://github.com/modelcontextprotocol/python-sdk
# - uv run python-sdk/examples/snippets/servers/streamable_config.py
# - comment out the skip decorator below


@pytest.mark.skip
async def test_mcp_server_http():
    from inspect_ai.tool import mcp_server_http

    server = mcp_server_http(url="http://localhost:8000/mcp")

    _, output = await get_model("openai/gpt-4o").generate_loop(
        "Please call the greet() tool with the name 'Bob'",
        tools=server,
    )
    assert "bob" in output.completion.lower()


@task
def react_mcp_task():
    server = mcp_server_stdio(command=sys.executable, args=[MCP_TEST_SERVER])
    return Task(
        dataset=MemoryDataset(
            [Sample("Use the add tool to compute 2 + 3. Report the result.")]
        ),
        solver=react(
            name="tool_worker",
            prompt="Use the available tools to solve the problem.",
            tools=[mcp_tools(server)],
        ),
        message_limit=10,
    )


@skip_if_no_openai
@skip_if_no_mcp_package
def test_react_mcp_connection():
    log = eval(react_mcp_task(), model="openai/gpt-4o")[0]
    assert log.status == "success"
    assert log.samples


@skip_if_no_openai
@skip_if_no_mcp_package
async def test_mcp_sampling_fn():
    from mcp.types import CreateMessageRequestParams, SamplingMessage, TextContent

    from inspect_ai.tool._mcp.sampling import sampling_fn

    with environ_var("INSPECT_EVAL_MODEL", "openai/gpt-4o"):
        result = await sampling_fn(
            None,
            CreateMessageRequestParams(
                messages=[
                    SamplingMessage(
                        role="user",
                        content=TextContent(type="text", text="What color is the sky?"),
                    )
                ],
                systemPrompt="You are a helpful assistant.",
                temperature=0.8,
                maxTokens=2048,
            ),
        )
        assert result.role == "assistant"
        assert isinstance(result.content, TextContent)
        assert "sky" in result.content.text or "mockllm" in result.content.text


@pytest.mark.slow
@skip_if_no_docker
def test_mcp_server_sandbox_nodejs():
    @solver
    def run_mcp_server():
        async def solve(state, generate):
            result = await sandbox().exec(["mcp-server-filesystem", "/"])
            if "MCP Filesystem Server" not in result.stderr:
                raise ValueError("Failed to run server")

            return state

        return solve

    dockerfile = Path(__file__).parent / "docker-mcp-server" / "Dockerfile"
    log = eval(
        Task(solver=[run_mcp_server()], sandbox=("docker", dockerfile.as_posix()))
    )[0]
    assert log.status == "success"


@skip_if_no_mcp_package
async def test_mcp_server_instructions_exposed():
    plain_server = _test_server()
    assert await plain_server.instructions() is None

    instructions_text = "Always call echo before answering."
    server = mcp_server_stdio(
        name="demo",
        command=sys.executable,
        args=[MCP_TEST_SERVER, "--instructions", instructions_text],
    )
    assert await server.instructions() == instructions_text

    async with mcp_connection(server):
        assert await server.instructions() == instructions_text
        filtered = cast(MCPToolSourceLocal, mcp_tools(server, tools=["echo"]))
        assert await filtered.instructions() == instructions_text


@skip_if_no_mcp_package
def test_mcp_server_instructions_reach_react_model():
    from inspect_ai.event._model import ModelEvent
    from inspect_ai.model import ChatMessageSystem

    instructions_text = "Always call echo before answering."
    server = mcp_server_stdio(
        name="demo",
        command=sys.executable,
        args=[MCP_TEST_SERVER, "--instructions", instructions_text],
    )
    log = eval(
        Task(
            dataset=[Sample(input="Say hello.")],
            solver=react(tools=[server]),
            message_limit=4,
        ),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    model_events = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
    assert model_events
    system_msgs = [m for m in model_events[0].input if isinstance(m, ChatMessageSystem)]
    assert system_msgs
    system_text = system_msgs[0].text
    if system_text.startswith("attachment://"):
        system_text = log.samples[0].attachments[
            system_text.removeprefix("attachment://")
        ]
    assert instructions_text in system_text
    assert "demo" in system_text

    # Also verify with prompt=None (no pre-existing system message) and submit=False
    log_no_prompt = eval(
        Task(
            dataset=[Sample(input="Say hello.")],
            solver=react(prompt=None, tools=[mcp_tools(server)], submit=False),
        ),
        model="mockllm/model",
    )[0]
    assert log_no_prompt.status == "success"
    assert log_no_prompt.samples is not None
    model_events = [
        e for e in log_no_prompt.samples[0].events if isinstance(e, ModelEvent)
    ]
    assert model_events
    system_msgs = [m for m in model_events[0].input if isinstance(m, ChatMessageSystem)]
    assert system_msgs
    system_text = system_msgs[0].text
    if system_text.startswith("attachment://"):
        system_text = log_no_prompt.samples[0].attachments[
            system_text.removeprefix("attachment://")
        ]
    assert instructions_text in system_text


@skip_if_no_mcp_package
def test_mcp_server_http_instructions():
    import time

    from inspect_ai.event._model import ModelEvent
    from inspect_ai.model import ChatMessageSystem
    from inspect_ai.tool import mcp_server_http

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    instructions_text = "Always call ping before answering."
    proc = subprocess.Popen(
        [
            sys.executable,
            MCP_TEST_SERVER,
            "--transport",
            "streamable-http",
            "--port",
            str(port),
            "--instructions",
            instructions_text,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # Wait for HTTP server to accept connections
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise TimeoutError(f"MCP HTTP test server did not start on port {port}")

        server = mcp_server_http(name="demo", url=f"http://127.0.0.1:{port}/mcp")
        log = eval(
            Task(
                dataset=[Sample(input="Say hello.")],
                solver=react(tools=[server], submit=False),
            ),
            model="mockllm/model",
        )[0]
        assert log.status == "success"
        assert log.samples is not None
        model_events = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
        assert model_events
        system_msgs = [
            m for m in model_events[0].input if isinstance(m, ChatMessageSystem)
        ]
        assert system_msgs
        system_text = system_msgs[0].text
        if system_text.startswith("attachment://"):
            system_text = log.samples[0].attachments[
                system_text.removeprefix("attachment://")
            ]
        assert instructions_text in system_text
    finally:
        proc.terminate()
        proc.wait(timeout=5)
