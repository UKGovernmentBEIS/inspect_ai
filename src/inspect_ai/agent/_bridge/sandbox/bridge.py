import contextlib
from collections.abc import Mapping, Sequence
from logging import getLogger
from typing import TYPE_CHECKING, AsyncIterator

import anyio
from shortuuid import uuid

from inspect_ai._util._async import raise_unwrapped
from inspect_ai._util.working import untracked_sandbox_execs
from inspect_ai.log._tamper_evident._writer import sample_record_writer
from inspect_ai.model._compaction.types import CompactionStrategy
from inspect_ai.model._model import (
    GenerateFilter,
    Model,
    ModelEventSink,
    ModelResolver,
    ModelResponseFilter,
)
from inspect_ai.tool._mcp._config import MCPServerConfigHTTP
from inspect_ai.tool._mcp._tools_bridge import BridgedToolsSpec
from inspect_ai.tool._sandbox_tools_utils.sandbox import sandbox_with_injected_tools
from inspect_ai.tool._tool import Tool
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.tool._tools._code_execution import CodeExecutionProviders
from inspect_ai.tool._tools._web_search._web_search import (
    WebSearchProviders,
)
from inspect_ai.util._anyio import inner_exception
from inspect_ai.util._checkpoint.checkpointer import Checkpointer
from inspect_ai.util._limit import combined_limit_error, first_or_combined_limit
from inspect_ai.util._sandbox._cli import SANDBOX_CLI
from inspect_ai.util._sandbox.exec_remote import (
    ExecCompleted,
    ExecOutput,
    ExecRemoteStreamingOptions,
    ExecStderr,
    ExecStdout,
)
from inspect_ai.util._sandbox.identity import sandbox_identity_scope
from inspect_ai.util._sandbox.service import find_control_flow

from ..._agent import AgentState
from ..util import resolve_bridge_code_execution, resolve_bridge_web_search
from .service import MODEL_SERVICE, run_model_service
from .types import SandboxAgentBridge

if TYPE_CHECKING:
    # deferred: importing `inspect_ai.approval` at module scope here cycles
    # through approval -> event -> scorer while `inspect_ai.agent` is still
    # initializing. Same reason `model/_call_tools.py` defers it.
    from inspect_ai.approval._policy import ApprovalPolicy

logger = getLogger(__name__)

BRIDGE_LISTEN_TIMEOUT = 60
"""Seconds a bridge in a sandbox identity scope waits for its proxy to listen."""

# Read by the model proxy (inspect_sandbox_tools/_agent_bridge/peer_uid.py).
_PEER_USER_ENV = f"{MODEL_SERVICE.upper()}_PEER_USER"

# Printed by the model proxy (inspect_sandbox_tools/_agent_bridge/proxy.py).
_LISTENING_PREFIX = "model_proxy: listening on "

_PROXY_STDERR_TAIL_CHARS = 64 * 1024
"""Characters of the model proxy's latest stderr kept for its error messages."""

_PROXY_STDERR_WARNING_CHARS = 4 * 1024
"""Characters of the model proxy's first stderr shown in its warning."""


@contextlib.asynccontextmanager
async def sandbox_agent_bridge(
    state: AgentState | None = None,
    *,
    model: str | None = None,
    model_aliases: dict[str, str | Model] | None = None,
    model_resolver: ModelResolver | None = None,
    filter: GenerateFilter | None = None,
    retry_refusals: int | None = None,
    compaction: CompactionStrategy | None = None,
    sandbox: str | None = None,
    port: int = 13131,
    poll_timeout_recovery: float | None = None,
    web_search: WebSearchProviders | bool | None = None,
    code_execution: CodeExecutionProviders | bool | None = None,
    client_mcp_servers: bool | None = None,
    bridged_tools: Sequence[BridgedToolsSpec] | None = None,
    model_event_sink: ModelEventSink | None = None,
    forward_generation_config: bool = False,
    approval: list["ApprovalPolicy"] | None = None,
    checkpointer: Checkpointer | None = None,
    forward_client_headers: Mapping[str, Sequence[str]] | None = None,
    response_filter: ModelResponseFilter | None = None,
) -> AsyncIterator[SandboxAgentBridge]:
    """Sandbox agent bridge.

    Provide Inspect integration for agents running inside sandboxes. Runs
    a proxy server in the container that provides REST endpoints for the OpenAI Completions API, OpenAI Responses API, Anthropic API, and Google API. This proxy server
    runs on port 13131 and routes requests to the current Inspect model provider.

    You should set `OPENAI_BASE_URL=http://localhost:13131/v1`, `ANTHROPIC_BASE_URL=http://localhost:13131`, or `GOOGLE_GEMINI_BASE_URL=http://localhost:13131` when executing
    the agent within the container and ensure that your agent targets the
    model name "inspect" when calling OpenAI, Anthropic, or Google. Requests for other
    model names are served by the eval's model unless `model_aliases` or
    `model_resolver` maps them elsewhere.

    The eval's configuration, not the agent's request, governs `service_tier`,
    `store`, `truncation` and the options of provider tools the agent declares;
    requests with `previous_response_id` are refused, and of the agent's HTTP
    headers only `Accept-Encoding` and those listed in `forward_client_headers`
    are forwarded.

    Sandbox commands run inside the block, such as the one that launches the
    agent, are not known work, because Inspect cannot see when a bridged agent
    is working: they do not count as working while a known wait (such as a
    model retry) is in progress. Otherwise their time counts as working, as
    any time does. The agent's model requests and bridged tool calls are
    known work.

    Inside a sandbox identity scope for its sandbox, the proxy serves only
    connections from sockets the scope's user owns, on `localhost` (both
    `127.0.0.1` and `::1`), and answers others with HTTP 403. Outside a scope
    it serves any connection on `127.0.0.1`.

    Args:
        state: Initial state for agent bridge. Used as a basis for yielding
            an updated state based on traffic over the bridge.
        model: Pin every request the bridge does not otherwise recognise to
            this model (e.g. "inspect/openai/gpt-6-luna"; the "inspect/" prefix is
            optional). Aliases, resolver results and the name "inspect" are not
            pinned. Defaults to `None`, which routes unrecognised names to the
            eval's active model ("inspect" means the same); map other names
            with `model_aliases`.
        model_aliases: Map of model name aliases. When a request uses a name
            that appears here, the corresponding value (a ``Model`` instance
            or model spec string) is used instead. Checked before the ``model``
            pin. Keys are the exact names the agent sends. Use this to reach a
            model other than the eval's model (e.g.
            ``{"claude-haiku-5-5": get_model("anthropic/claude-haiku-5-5")}``),
            including a model role the agent is meant to call
            (``{"subagent": get_model(role="subagent")}``). Every key is a
            model the agent can call, so do not alias a role such as a grader.
        model_resolver: Dynamic routing policy called with the requested model
            name (provider-qualified on a provider-specific endpoint, e.g.
            ``openai/gpt-5.1``). Checked after ``model_aliases`` and before the ``model``
            pin; return a ``Model``/spec to route the request there, or
            ``None`` to defer. Routes by policy without enumerating every name.
        filter: Filter for bridge model generation.
        retry_refusals: Should refusals be retried? (pass number of times to retry)
        compaction: Compact the conversation when it it is close to overflowing
            the model's context window. See [Compaction](https://inspect.aisi.org.uk/compaction.html) for details on compaction strategies.
        sandbox: Sandbox to run model proxy server within.
        port: Port to run proxy server on.
        poll_timeout_recovery: Seconds to keep re-polling the proxy server's
            process after a poll of it times out. Defaults to `None`, where a
            proxy poll that times out fails the sample. Each re-issued poll can
            wait the proxy's full 600-second poll timeout, so recovery can run
            past this value by about that much (see
            `ExecRemoteCommonOptions.poll_timeout_recovery`).
        web_search: Configuration for mapping model internal web_search tools to
            Inspect. Withheld by default: a sandboxed agent that names the native
            tool in a request would otherwise reach the web through the model
            provider, bypassing the sandbox's own network policy. Pass `True` to
            map to the internal provider of the target model (supported for
            OpenAI, Anthropic, Gemini, Grok, and Perplexity), or a configuration
            to use an external provider like Tavily or Exa for models that don't
            support internal search.
        code_execution: Configuration for mapping model internal code_execution
            tools to Inspect. Withheld by default (see `web_search`). Pass `True`
            to map to the internal provider of the target model (supported for
            OpenAI, Anthropic, Google, and Grok); if the provider does not support
            native code execution then the bash() tool will be provided
            (note that this requires a sandbox by declared for the task).
        client_mcp_servers: Honor MCP servers declared by the sandboxed agent
            (defaults to `False`). When enabled, the agent may name any server URL
            and the model provider will connect to it. Prefer `bridged_tools` for
            exposing tools you choose.
        bridged_tools: Host-side Inspect tools to expose to the sandboxed agent
            via MCP protocol. Each BridgedToolsSpec creates an MCP server that
            makes the specified tools available to the agent. A bridged tool
            executes only for a call the model proposed in a bridged generation,
            once per proposal, unless its spec sets `require_proposal=False`
            (see `BridgedToolsSpec`); an agent that calls host tools from
            model-written code, such as Codex CLI in code mode, needs that
            opt-out. The resolved MCPServerConfigStdio objects
            to pass to CLI agents are available via bridge.mcp_server_configs.
        model_event_sink: Optional sink that takes ownership of `ModelEvent`
            emission for calls routed through the bridge. When set, the bridge
            installs it around `model.generate()`. The sink decides under which
            span each generation runs (its optional `on_start`) and when each
            event is emitted to the transcript (`on_pending`/`on_complete`); see
            `ModelEventSink`. A host tool call the model proposed is recorded in the span the sink set
            on the proposing `ModelEvent` by the time `on_complete` returns,
            and is recorded right away: a span set later, or a `ModelEvent`
            the sink emits later, is not matched up with it.
        forward_generation_config: Forward client generation parameters (e.g.
            `max_tokens`, `temperature`, reasoning effort) to the model. Defaults
            to `False`, in which case those parameters are dropped and the resolved
            Inspect model config and provider defaults govern generation (structural
            parameters like the system prompt, tools, and response format are always
            forwarded). Set `True` for faithful-proxy behavior where the client's
            generation parameters are authoritative.
        approval: Approval policies for tool calls made by the bridged agent.
            Temporarily replaces any active approval policies for the duration of
            each approval. Eval-level and task-level policies already apply without
            this, but an `approval()` block entered inside the agent body does not
            reach the sandbox service task — pass policies here instead. A rejected
            tool call is never handed to the agent: the model is told it was
            rejected and generation is retried.
        checkpointer: Checkpointer to drive through the bridge. When provided,
            the bridge ticks it after each generation and registers its agent
            state (messages, output, compaction prefix) for checkpoint backup
            and restore, so a checkpointed run survives resume. Defaults to
            `None` (no checkpointing).
        forward_client_headers: Client request headers the sandboxed agent may
            send to the model provider, mapping each header name
            (case-insensitive) to its allowed values, e.g.
            `{"anthropic-beta": ["context-management-2025-06-27"]}`. A
            comma-separated value is matched one item at a time, so a listed
            value cannot contain a comma; items not listed are dropped with a
            warning, and the header is dropped when none remain. Defaults to
            `None`: no client header is forwarded except `Accept-Encoding`.
            `Accept-Encoding` and credential and transport headers (e.g.
            `Authorization`, `api-key`, `x-goog-api-key`, `x-amz-*`, `Host`,
            `Content-Type`) cannot be listed.
        response_filter: Filter that can replace model output after generation
            (see ``ModelResponseFilter``). Return ``None`` to pass through;
            return a ``ModelOutput`` to replace the response.
    """
    if (writer := sample_record_writer()) is not None:
        writer.check_supported(bridged_tools=bridged_tools)

    # instance id for this bridge
    instance = f"proxy_{uuid()}"

    # resolve sandbox
    sandbox_env = await sandbox_with_injected_tools(sandbox_name=sandbox)

    # inside an identity scope the proxy serves only the scope's user
    proxy_env = {
        f"{MODEL_SERVICE.upper()}_PORT": str(port),
        f"{MODEL_SERVICE.upper()}_INSTANCE": instance,
    }
    scope = sandbox_identity_scope(sandbox_env)
    if scope is not None:
        proxy_env[_PEER_USER_ENV] = scope.user

    # resolve granted capabilities. These default to withheld: the sandboxed agent
    # can otherwise obtain them just by naming the native tool in a request, which
    # reaches the web through the model provider even when the sandbox has no
    # network egress of its own.
    web_search_grant = resolve_bridge_web_search(web_search, default_grant=False)
    code_execution_grant = resolve_bridge_code_execution(
        code_execution, default_grant=False
    )
    allow_remote_mcp = False if client_mcp_servers is None else client_mcp_servers

    # create a state value that will be used to track mesages going over the bridge
    state = state or AgentState(messages=[])

    # Track whether the agent completed successfully. If so, cleanup errors
    # should be logged but not cause the sample to fail.
    agent_completed = False

    bridge: SandboxAgentBridge | None = None
    proxy_events: AsyncIterator[ExecOutput] | None = None
    proxy_stderr = _ProxyStderr()
    try:
        async with anyio.create_task_group() as tg:
            # event to signal startup of model service
            started = anyio.Event()

            # create the bridge (will register bridged tools below)
            bridge = SandboxAgentBridge(
                state=state,
                filter=filter,
                retry_refusals=retry_refusals,
                compaction=compaction,
                port=port,
                model=model,
                model_aliases=model_aliases,
                model_resolver=model_resolver,
                model_event_sink=model_event_sink,
                forward_generation_config=forward_generation_config,
                approval=approval,
                checkpointer=checkpointer,
                allow_remote_mcp=allow_remote_mcp,
                forward_client_headers=forward_client_headers,
                response_filter=response_filter,
            )

            # register bridged tools with the bridge
            seen_names: set[str] = set()
            for spec in bridged_tools or []:
                if spec.name in seen_names:
                    raise ValueError(
                        f"Duplicate bridged_tools name: '{spec.name}'. "
                        "Each BridgedToolsSpec must have a unique name."
                    )
                seen_names.add(spec.name)
                config = _register_bridged_tools(bridge, spec, port)
                bridge.mcp_server_configs.append(config)
            bridge.warn_indistinct_tools()

            # sandbox service that receives model requests (and tool calls)
            tg.start_soon(
                run_model_service,
                sandbox_env,
                web_search_grant,
                code_execution_grant,
                bridge,
                instance,
                started,
            )

            # wait for model service to start
            await started.wait()

            # proxy server that runs in container and forwards to sandbox service
            proxy = await sandbox_env.exec_remote(
                cmd=[SANDBOX_CLI, "model_proxy"],
                options=ExecRemoteStreamingOptions(
                    concurrency=False,
                    user=sandbox_env._tools_user,
                    env=proxy_env,
                    poll_timeout=600,
                    poll_timeout_recovery=poll_timeout_recovery,
                ),
            )

            # monitor proxy for unexpected death (and, in a scope, its listening)
            listening = anyio.Event() if scope is not None else None
            proxy_events = aiter(proxy)
            tg.start_soon(_monitor_proxy, proxy_events, listening, proxy_stderr)

            # monitor for a sample failure requested from the service task
            # (fail_on_refusal, a response filter failure, an invalid approver
            # modification, a host tool bug). A termination needs no monitor:
            # the service dispatcher propagates it out of run_model_service.
            tg.start_soon(_monitor_failure, bridge)

            # main agent
            try:
                if listening is not None:
                    await _wait_for_listening(listening)
                with untracked_sandbox_execs():
                    yield bridge
                agent_completed = True
            finally:
                with anyio.CancelScope(shield=True):
                    # ensure the process terminates (no-op if already dead)
                    await proxy.kill()

                # ensure the scope is cancelled
                tg.cancel_scope.cancel()
    except Exception as ex:
        # A termination ends the sample even if the agent completed first: the
        # service dispatcher answers a terminating request before raising, so the
        # scaffold can read that reply and exit before the termination arrives.
        termination = find_control_flow(ex)
        if termination is not None:
            raise termination from ex
        # A requested failure or a generation limit takes the place of the
        # error the agent unwound with (often the scaffold's, after it read the
        # error reply). A cancellation from an enclosing scope is not an
        # Exception, so it passes through unchanged for that scope to handle.
        error = await _error_after_unwind(bridge, ex)
        if error is not None:
            raise_unwrapped(ex, error)
        # If the agent completed successfully but we got an error during cleanup,
        # log the error but don't fail the sample.
        if agent_completed:
            logger.warning(
                f"Error during sandbox_agent_bridge cleanup (agent completed successfully): {inner_exception(ex)}"
            )
        else:
            # Error occurred before or during agent execution
            raise_unwrapped(ex, first_or_combined_limit(ex))
    finally:
        if proxy_events is not None:
            with anyio.CancelScope(shield=True):
                await _read_remaining_stderr(proxy_events, proxy_stderr)
            proxy_stderr.warn_at_stop()
    # the agent returned after a failure was requested or a limit was reached
    error = await _error_after_unwind(bridge, None)
    if error is not None:
        raise error


async def _error_after_unwind(
    bridge: SandboxAgentBridge | None, unwound: Exception | None
) -> Exception | None:
    """The error to raise once the agent has unwound, if any.

    A requested sample failure (`SandboxAgentBridge.request_fail`), else the
    limits kept (`SandboxAgentBridge.generation_limit`), with every limit
    error the agent `unwound` with added to them. A failure
    `_monitor_failure` raised, so the agent unwound with it, is returned as
    is. Otherwise a pending enclosing cancellation is delivered first: it
    passes through, and a failure the monitor had not yet raised is lost with
    the limits (decision: Ransom, 2026-10-29).
    """
    if bridge is None:
        return None
    failure = bridge._failure
    if failure is not None and unwound is not None and _holds(unwound, failure):
        return failure
    if failure is None and unwound is not None and bridge.generation_limit is not None:
        escaping = combined_limit_error(unwound)
        if escaping is not None:
            bridge.keep_limits(escaping)
    error = failure or bridge.generation_limit
    if error is not None:
        await _deliver_enclosing_cancellation()
    return error


def _holds(group: Exception, error: Exception) -> bool:
    """Whether `group` is `error` or holds it as a member."""
    if isinstance(group, BaseExceptionGroup):
        return group.subgroup(lambda member: member is error) is not None
    return group is error


async def _deliver_enclosing_cancellation() -> None:
    """Raise a cancellation an enclosing scope requested, if any.

    A cancellation requested while the bridge shut down in its shielded scope
    can be left undelivered on asyncio once the task group exits. Delivering it
    before an error is raised in its place lets it pass through unchanged, as
    when it arrives earlier.
    """
    await anyio.lowlevel.checkpoint_if_cancelled()


async def _wait_for_listening(listening: anyio.Event) -> None:
    """Wait until the model proxy reports that it listens on its port.

    The proxy process exists before it binds. Until it listens, another user
    listening on the port could receive the agent's requests and answer them.
    A proxy that exits first is reported by `_monitor_proxy`, which cancels
    this wait.

    Raises:
        RuntimeError: The proxy did not report listening within
            `BRIDGE_LISTEN_TIMEOUT` seconds.
    """
    try:
        with anyio.fail_after(BRIDGE_LISTEN_TIMEOUT):
            await listening.wait()
    except TimeoutError:
        raise RuntimeError(
            "The sandbox agent bridge's model proxy did not report listening "
            f"within {BRIDGE_LISTEN_TIMEOUT} seconds."
        ) from None


def _extract_mcp_instructions(tools: Sequence[Tool]) -> str | None:
    seen: list[str] = []
    for tool in tools:
        instructions = getattr(tool, "_mcp_instructions", None)
        if (
            isinstance(instructions, str)
            and instructions
            and instructions not in seen
        ):
            seen.append(instructions)
    return "\n\n".join(seen) if seen else None


def _register_bridged_tools(
    bridge: SandboxAgentBridge, spec: BridgedToolsSpec, port: int
) -> MCPServerConfigHTTP:
    """Register bridged tools with the bridge and return MCP config.

    Tools are registered in bridge.bridged_tools for execution by the service.
    Returns an MCPServerConfigHTTP with URL pointing to the MCP HTTP endpoint.
    """
    instructions = (
        spec.instructions
        if spec.instructions is not None
        else _extract_mcp_instructions(spec.tools)
    )
    bridge.register_bridged_tools(
        spec.name,
        {ToolDef(tool).name: tool for tool in spec.tools},
        require_proposal=spec.require_proposal,
        instructions=instructions,
    )

    # Return MCP config with HTTP URL
    return MCPServerConfigHTTP(
        name=spec.name,
        type="http",
        url=f"http://localhost:{port}/mcp/{spec.name}",
        tools="all",
    )


async def _monitor_failure(bridge: SandboxAgentBridge) -> None:
    """Raise the error a bridged generation or tool call asked the sample to fail with.

    Bridged generations and host tool calls run in the sandbox service task,
    whose dispatcher turns their exceptions into RPC error responses, except a
    limit or a termination (see `SandboxAgentBridge.request_fail`). Raising here
    instead puts the error in the bridge's own task group, so it unwinds the
    agent and reaches the sample runner.
    """
    await bridge._failure_requested.wait()
    assert bridge._failure is not None
    raise bridge._failure


class _ProxyStderr:
    """The model proxy's stderr, as the bridge logs and keeps it.

    The proxy writes to stderr only when something fails, including a request
    it answers with an error and keeps serving. Every piece is logged at debug
    level. So that a failure is visible at the default log level without one
    warning per piece, the first piece is also logged as a warning, cut to its
    last `_PROXY_STDERR_WARNING_CHARS` characters, and `warn_at_stop` logs the
    kept tail once more when the bridge stops, if more arrived after the first
    warning. Only the last `_PROXY_STDERR_TAIL_CHARS` characters are kept.
    """

    def __init__(self) -> None:
        self._tail = ""
        self._truncated = False
        self._warned = False
        self._more_since_warning = False

    def add(self, data: str) -> None:
        """Log a piece of stderr and keep it in the tail."""
        logger.debug("model_proxy stderr: %s", data.rstrip())
        if not data.strip():
            return
        if self._warned:
            self._more_since_warning = True
        else:
            self._warned = True
            logger.warning(
                "Sandbox agent bridge model proxy stderr:\n%s",
                _last_chars(data.rstrip(), _PROXY_STDERR_WARNING_CHARS),
            )
        self._tail += data
        if len(self._tail) > _PROXY_STDERR_TAIL_CHARS:
            self._tail = self._tail[-_PROXY_STDERR_TAIL_CHARS:]
            self._truncated = True

    @property
    def output(self) -> str:
        """The kept tail, marked when earlier output was cut."""
        return (
            f"[earlier output truncated]\n{self._tail}"
            if self._truncated
            else self._tail
        )

    def warn_at_stop(self) -> None:
        """Log the kept tail as a warning if stderr arrived after the first warning."""
        if self._more_since_warning:
            logger.warning(
                "Sandbox agent bridge model proxy stderr when the bridge stopped:\n%s",
                self.output.rstrip(),
            )


def _last_chars(text: str, limit: int) -> str:
    """The last `limit` characters of `text`, marked when cut."""
    if len(text) <= limit:
        return text
    return f"[earlier output truncated]\n{text[-limit:]}"


async def _monitor_proxy(
    events: AsyncIterator[ExecOutput],
    listening: anyio.Event | None = None,
    stderr: _ProxyStderr | None = None,
) -> None:
    """Monitor the proxy process event stream and raise if it dies unexpectedly.

    With `listening`, set it when the proxy prints its listening line to stdout,
    which only the proxy process can write; stdout is buffered only until then.
    A proxy that exits before printing it raises, whatever its exit status.
    Stderr is added to `stderr` (see `_ProxyStderr`), whose kept tail the
    error messages carry.
    """
    stderr = stderr or _ProxyStderr()
    stdout = ""
    while (event := await _next_event(events)) is not None:
        if (
            isinstance(event, ExecStdout)
            and listening is not None
            and not listening.is_set()
        ):
            *lines, stdout = (stdout + event.data).split("\n")
            if any(line.startswith(_LISTENING_PREFIX) for line in lines):
                listening.set()
                stdout = ""
        if isinstance(event, ExecStderr):
            stderr.add(event.data)
        if isinstance(event, ExecCompleted):
            output = stderr.output
            if listening is not None and not listening.is_set():
                raise RuntimeError(
                    f"Model proxy process exited before it was listening: {output}"
                )
            if not event.success:
                raise RuntimeError(
                    f"Model proxy process exited unexpectedly with failure: {output}."
                )


async def _read_remaining_stderr(
    events: AsyncIterator[ExecOutput], stderr: _ProxyStderr
) -> None:
    """Add the proxy stderr `_monitor_proxy` had not read when the bridge stopped.

    The bridge calls this after its task group exits, so the proxy is killed
    and the monitor has stopped: this is the iterator's only reader. The kill
    returns the output written since the last poll, such as the traceback of a
    request that failed just before the agent finished, and the monitor may
    have stopped before reading it (cancelled, or ended by a poll that answered
    while the kill was pending). A killed process's iterator yields only that
    output and makes no further call to the sandbox.
    """
    while (event := await _next_event(events)) is not None:
        if isinstance(event, ExecStderr):
            stderr.add(event.data)


async def _next_event(events: AsyncIterator[ExecOutput]) -> ExecOutput | None:
    """The next proxy event, or None at the end.

    An `ExecRemoteProcess` can be iterated only once, so the monitor and the
    bridge's final read share one iterator and step it directly.
    """
    try:
        return await anext(events)
    except StopAsyncIteration:
        return None
