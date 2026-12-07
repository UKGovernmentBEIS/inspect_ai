from contextlib import AbstractContextManager
from logging import getLogger  # noqa: E402
from typing import Awaitable, Callable, Protocol, TypeGuard, cast

import anyio
from pydantic import JsonValue

from inspect_ai._sentinel._scope import solving
from inspect_ai._sentinel._sidecar._lookup import SAMPLE_FAILURES
from inspect_ai.model._call_tools import get_tools_info
from inspect_ai.model._model import (
    ModelRefusalError,
    _check_limits_before_dispatch,
    dispatch_guard,
)
from inspect_ai.tool._tools._code_execution import CodeExecutionProviders
from inspect_ai.tool._tools._web_search._web_search import WebSearchProviders
from inspect_ai.util._json import json_schema_dump
from inspect_ai.util._limit import (
    Limit,
    LimitExceededError,
    UnmeteredCallError,
    _Node,
    check_turn_limit,
    sample_limits,
)
from inspect_ai.util._sandbox import SandboxEnvironment, sandbox_service
from inspect_ai.util._sandbox.service import find_control_flow

from .._errors import PROVIDER_ERROR_KEY, ResponseFilterError, provider_error_payload
from ..anthropic_api import inspect_anthropic_api_request
from ..bridge import filter_sandbox_client_headers
from ..completions import inspect_completions_api_request
from ..google_api import inspect_google_api_request
from ..responses import inspect_responses_api_request
from .host_tool import execute_host_tool
from .types import SandboxAgentBridge

logger = getLogger(__name__)

MODEL_SERVICE = "bridge_model_service"

_BRIDGE_SAMPLE_FAILURES: tuple[type[Exception], ...] = (
    *SAMPLE_FAILURES,
    UnmeteredCallError,
)
"""The errors a bridged generation raises to fail its sample: a sentinel sidecar's (`SAMPLE_FAILURES`) and a refused call to an unpriced model under a cost limit."""


class GenerateMethod(Protocol):
    async def __call__(
        self,
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]: ...


def _forward_provider_errors(
    generate: GenerateMethod, bridge: SandboxAgentBridge
) -> GenerateMethod:
    """Convert a failed generate into a forwardable provider-error result.

    Any exception from the wrapped generate is returned (not raised) under
    `PROVIDER_ERROR_KEY` so the sandbox service RPC delivers it via the `result`
    channel. This lets the model proxy emit a provider-dialect error response
    with the provider's status, which an error on the RPC `error` channel does
    not carry.

    A termination is re-raised: a `TerminateSampleError` (from an approver's
    `terminate` decision, too many consecutive rejections, or a request or
    response filter), bare or anywhere in the exception as `find_control_flow`
    finds it. The sandbox service dispatcher answers the RPC and propagates the
    termination out of the service task, which ends the sample.

    A `ModelRefusalError` (`fail_on_refusal`) and a `ResponseFilterError` (a
    `response_filter` is eval logic, not a passive observer) must also end the
    sample, but the dispatcher would turn a re-raise into an RPC error, so they
    are signalled through `bridge.request_fail` (raised on the agent's side by
    the bridge's monitor task) while the scaffold still gets an error reply.
    So are the errors a call through a sentinel sidecar raises to fail its
    sample (`SAMPLE_FAILURES`): a sample the sidecar refused, a call it couldn't
    judge, including one of a sample it lost, which a sample retry registers
    again, and a registration that failed. So is an `UnmeteredCallError`, a
    call to a model with no cost data refused under a cost limit. Their types
    are kept, so the sample runner retries or refuses the sample as it does a
    native agent's.

    A `LimitExceededError` (message, token, cost or turn limit), bare or in an
    exception group such as a filter's task group, is returned as an error
    reply too. The first limit reached is recorded in `bridge.generation_limit`:
    once the agent has unwound, `sandbox_agent_bridge` raises it, so the scope
    that applied it (`run()`, or the sample) handles it, as for a native agent.
    A later limit replaces it only when it encloses it (see `_encloses`), so a
    sample limit reached by a concurrent generation is not lost behind an inner
    limit that a caller catches.
    A limit only in an exception's cause or context is not recorded: it was
    handled, or replaced by the error that escaped (a refusal reduced from a
    response filter's group, a `ResponseFilterError`, a fallback's provider
    error), which takes its own route. A group of only limits and refusals
    that holds a limit, such as a generate filter's, counts as its first
    member, as a response filter's group does: a refusal first fails the
    sample, a limit first is recorded. Other errors in a group a limit was
    selected from are logged, as for any error forwarded with no HTTP status.

    A turn limit is checked after a generation, so a request that arrives
    once one is exceeded gets its error reply without another generation.
    Once a limit is recorded the agent is ending, so a later request (a
    scaffold retrying after its error reply) gets the recorded limit's error
    reply without compaction, filter or generation. A token or cost limit
    already reached is checked first, so one enclosing the recorded limit
    still replaces it. A request already in flight when a limit is recorded
    makes no further provider call (a compaction or a generation): each is
    refused with a copy of the recorded limit, after any wait for the
    compaction lock, a connection slot, the pause gate or a retry.
    """

    async def generate_forwarding_errors(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        try:
            check_turn_limit()
            if bridge.generation_limit is not None:
                _check_limits_before_dispatch()
                return {
                    PROVIDER_ERROR_KEY: cast(
                        JsonValue, provider_error_payload(bridge.generation_limit)
                    )
                }
            with _refuse_after_a_recorded_limit(bridge):
                return await generate(json_data, headers)
        except Exception as ex:
            if find_control_flow(ex) is not None:
                # the service dispatcher ends the sample with it
                raise
            # a failure the sidecar raised, or an unpriced model's refusal,
            # fails the sample whatever else the generation raised beside it,
            # a limit included
            failed = _first_sample_failure(ex)
            if failed is not None:
                bridge.request_fail(failed)
                return {
                    PROVIDER_ERROR_KEY: cast(JsonValue, provider_error_payload(failed))
                }
            control = _first_control(ex)
            if isinstance(control, LimitExceededError):
                # only one is raised, so the others are not kept; no local
                # holds a displaced one, since this frame stays in the
                # traceback of the error that replaces it
                if bridge.generation_limit is None or _encloses(
                    control, bridge.generation_limit
                ):
                    bridge.generation_limit = control
                _warn_other_errors(ex)
                return {PROVIDER_ERROR_KEY: cast(JsonValue, provider_error_payload(ex))}
            failure = control or ex
            if isinstance(failure, (ModelRefusalError, ResponseFilterError)):
                bridge.request_fail(failure)
                # no non-provider-error warning: the failure is reported once,
                # by the sample error the monitor task raises
                return {
                    PROVIDER_ERROR_KEY: cast(JsonValue, provider_error_payload(failure))
                }
            payload = provider_error_payload(ex)
            # A payload with no recoverable HTTP status almost always means the
            # failure came from our own request translation rather than the
            # provider (a provider error carries a status). Log it with a
            # traceback so a real bug isn't silently masked by forwarding it to
            # the client as an error response.
            if payload["status"] is None:
                logger.warning(
                    "Agent bridge model request failed with a non-provider error "
                    "(forwarding to the client as an error response): %s",
                    ex,
                    exc_info=True,
                )
            return {PROVIDER_ERROR_KEY: cast(JsonValue, payload)}

    return generate_forwarding_errors


def _refuse_after_a_recorded_limit(
    bridge: SandboxAgentBridge,
) -> AbstractContextManager[None]:
    """Refuse each provider call made in this context once `bridge` has recorded a limit.

    The call raises a copy of the recorded limit (see `dispatch_guard`).
    """

    def refuse() -> None:
        recorded = bridge.generation_limit
        if recorded is not None:
            # a copy: raising the recorded error would add this call's
            # frames to the traceback it is raised to the agent with
            raise LimitExceededError(
                recorded.type,
                value=recorded.value,
                limit=recorded.limit,
                message=recorded.message,
                source=recorded.source,
            )

    return dispatch_guard(refuse)


def _encloses(outer: LimitExceededError, inner: LimitExceededError) -> bool:
    """Whether the limit that raised `outer` encloses the one that raised `inner`.

    It does when it is an ancestor of `inner`'s in the same limit tree, or,
    while the solvers run, one of the sample's own limits (the roots of the
    live limit trees) while `inner`'s is not. Other limits in different trees
    are not compared: outside the solve (scorers run after the sample's limits
    have exited) a tree's root can be an agent's limit, so nesting across trees
    cannot be told. A limit error with no source, or a source in no limit tree,
    encloses nothing and is enclosed by nothing.
    """
    outer_node, inner_node = outer.source, inner.source
    if not _in_tree(outer_node) or not _in_tree(inner_node):
        return False
    roots = _sample_roots()
    if any(outer.source is root for root in roots):
        return not any(inner.source is root for root in roots)
    node: _Node | None = inner_node.parent
    while node is not None:
        if node is outer_node:
            return True
        node = node.parent
    return False


def _sample_roots() -> list[Limit]:
    """The sample's own limits while its solvers run, else none."""
    if not solving():
        return []
    limits = sample_limits()
    return [
        limits.token,
        limits.cost,
        limits.message,
        limits.turn,
        limits.working,
        limits.time,
    ]


def _in_tree(source: Limit | None) -> TypeGuard[_Node]:
    """Whether `source` is a limit tree node that has been entered (so has a parent)."""
    return isinstance(source, _Node) and source._entered


def _first_control(ex: Exception) -> LimitExceededError | ModelRefusalError | None:
    """The limit to record, or refusal to fail with, for a failed generation.

    The first limit of `ex` and its group members, except that a group of only
    limits and refusals that holds a limit counts as its first member, depth
    first in order, as `_apply_response_filter` reduces a response filter's
    group.
    """
    if isinstance(ex, ExceptionGroup):
        control, rest = ex.split((LimitExceededError, ModelRefusalError))
        if (
            control is not None
            and rest is None
            and control.subgroup(LimitExceededError) is not None
        ):
            first: Exception = control
            while isinstance(first, ExceptionGroup):
                first = first.exceptions[0]
            return cast(LimitExceededError | ModelRefusalError, first)
    return _first_limit(ex)


def _first_sample_failure(ex: Exception) -> Exception | None:
    """The first of `_BRIDGE_SAMPLE_FAILURES` among `ex` and its group members, depth first in order, as a filter that generates in a task group raises it wrapped."""
    if isinstance(ex, _BRIDGE_SAMPLE_FAILURES):
        return ex
    if isinstance(ex, ExceptionGroup):
        failures = ex.subgroup(_BRIDGE_SAMPLE_FAILURES)
        if failures is not None:
            first: Exception = failures
            while isinstance(first, ExceptionGroup):
                first = first.exceptions[0]
            return first
    return None


def _warn_other_errors(ex: Exception) -> None:
    """Log the members of a group other than limits and refusals, with their traceback.

    They are likely bugs (a filter's own), which the limit's error reply would
    otherwise mask.
    """
    if isinstance(ex, ExceptionGroup):
        _, rest = ex.split((LimitExceededError, ModelRefusalError))
        if rest is not None:
            logger.warning(
                "Agent bridge model request reached a limit and failed with other "
                "errors (forwarding the limit to the client as an error response): %s",
                rest,
                exc_info=rest,
            )


def _first_limit(ex: BaseException) -> LimitExceededError | None:
    """The first `LimitExceededError` of `ex` and its group members, depth first in order."""
    if isinstance(ex, LimitExceededError):
        return ex
    if isinstance(ex, BaseExceptionGroup):
        for member in ex.exceptions:
            limit = _first_limit(member)
            if limit is not None:
                return limit
    return None


async def run_model_service(
    sandbox: SandboxEnvironment,
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: SandboxAgentBridge,
    instance: str,
    started: anyio.Event,
) -> None:
    """Serve the bridge's model service to its proxy.

    The service's request queue is private to the tools user, the user the
    proxy runs as, so no other user (the sandbox's default user included) can
    submit requests past the proxy's check of the client's user. Every bridge
    does this, scoped or not: bridges' queues share one parent directory, which
    must have one owner.
    """
    await sandbox_service(
        name=MODEL_SERVICE,
        methods={
            "generate_completions": _forward_provider_errors(
                generate_completions(bridge), bridge
            ),
            "generate_responses": _forward_provider_errors(
                generate_responses(web_search, code_execution, bridge), bridge
            ),
            "generate_anthropic": _forward_provider_errors(
                generate_anthropic(web_search, code_execution, bridge), bridge
            ),
            "generate_google": _forward_provider_errors(
                generate_google(web_search, code_execution, bridge), bridge
            ),
            "initialize_mcp": initialize_mcp(bridge),
            "list_tools": list_tools(bridge),
            "call_tool": call_tool(bridge),
        },
        until=lambda: False,
        sandbox=sandbox,
        user=sandbox._tools_user,
        instance=instance,
        polling_interval=2,
        started=started,
        requires_python=False,
    )


def generate_completions(
    bridge: SandboxAgentBridge,
) -> GenerateMethod:
    async def generate(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        completion = await inspect_completions_api_request(
            json_data,
            filter_sandbox_client_headers(headers, bridge.forward_client_headers),
            bridge,
        )
        return completion.model_dump(mode="json", warnings=False)

    return generate


def generate_responses(
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: SandboxAgentBridge,
) -> GenerateMethod:
    async def generate(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        completion = await inspect_responses_api_request(
            json_data,
            filter_sandbox_client_headers(headers, bridge.forward_client_headers),
            web_search,
            code_execution,
            bridge,
        )
        return completion.model_dump(mode="json", warnings=False)

    return generate


def generate_anthropic(
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: SandboxAgentBridge,
) -> GenerateMethod:
    async def generate(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        completion = await inspect_anthropic_api_request(
            json_data,
            filter_sandbox_client_headers(headers, bridge.forward_client_headers),
            web_search,
            code_execution,
            bridge,
        )
        return completion.model_dump(mode="json", warnings=False)

    return generate


def generate_google(
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: SandboxAgentBridge,
) -> GenerateMethod:
    async def generate(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        del headers
        completion = await inspect_google_api_request(
            json_data, web_search, code_execution, bridge
        )
        return completion

    return generate


def initialize_mcp(
    bridge: SandboxAgentBridge,
) -> Callable[[str], Awaitable[JsonValue]]:
    """Return initialization metadata (e.g. instructions) for a bridged tools server."""

    async def execute(server: str) -> JsonValue:
        if server not in bridge.bridged_tools:
            raise ValueError(f"Unknown bridged tools server: {server}")

        result: dict[str, JsonValue] = {}
        instructions = bridge.bridged_tools_instructions.get(server)
        if instructions is not None:
            result["instructions"] = instructions
        return result

    return execute


def list_tools(
    bridge: SandboxAgentBridge,
) -> Callable[[str], Awaitable[JsonValue]]:
    """Return tool schemas for a bridged tools server."""

    async def execute(server: str) -> JsonValue:
        if server not in bridge.bridged_tools:
            raise ValueError(f"Unknown bridged tools server: {server}")

        tools = list(bridge.bridged_tools[server].values())
        tools_info = get_tools_info(tools)

        return [
            {
                "name": info.name,
                "description": info.description,
                "inputSchema": json_schema_dump(info.parameters),
            }
            for info in tools_info
        ]

    return execute


def call_tool(
    bridge: SandboxAgentBridge,
) -> Callable[[str, str, JsonValue], Awaitable[JsonValue]]:
    """Execute a bridged tool and return its result (`execute_host_tool`).

    Once the bridge has recorded a limit, a model call the tool makes is
    refused before it reaches the provider, as a generation request's is (see
    `_forward_provider_errors`). The tool gets the limit error, which the
    scaffold reads as a tool error.
    """

    async def execute(server: str, tool: str, arguments: JsonValue) -> JsonValue:
        with _refuse_after_a_recorded_limit(bridge):
            return await execute_host_tool(bridge, server, tool, arguments)

    return execute
