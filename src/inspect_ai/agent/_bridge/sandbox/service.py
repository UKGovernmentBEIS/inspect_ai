from logging import getLogger  # noqa: E402
from typing import Awaitable, Callable, Protocol, cast

import anyio
from pydantic import JsonValue

from inspect_ai._sentinel._sidecar._lookup import SAMPLE_FAILURES
from inspect_ai.model._call_tools import get_tools_info
from inspect_ai.model._model import (
    ModelRefusalError,
    _check_limits_before_dispatch,
)
from inspect_ai.tool._tools._code_execution import CodeExecutionProviders
from inspect_ai.tool._tools._web_search._web_search import WebSearchProviders
from inspect_ai.util._json import json_schema_dump
from inspect_ai.util._limit import (
    LimitExceededError,
    UnmeteredCallError,
    combined_limit_error,
    first_or_combined_limit,
)
from inspect_ai.util._sandbox import SandboxEnvironment, sandbox_service
from inspect_ai.util._sandbox.service import find_control_flow

from .._errors import PROVIDER_ERROR_KEY, ResponseFilterError, provider_error_payload
from ..anthropic_api import inspect_anthropic_api_request
from ..bridge import filter_sandbox_client_headers
from ..completions import inspect_completions_api_request
from ..google_api import inspect_google_api_request
from ..responses import (
    inspect_alpha_search_request,
    inspect_responses_api_request,
)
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
    again, a registration that failed, and a call Inspect can't finish, as
    one paused for a person at a later request. So is an `UnmeteredCallError`, a
    call to a model with no cost data refused under a cost limit. Their types
    are kept, so the sample runner retries or refuses the sample as it does a
    native agent's.

    A `LimitExceededError` (message, token, cost or turn limit), bare or in an
    exception group such as a filter's task group, is returned as an error
    reply too. Every limit in it is kept (`SandboxAgentBridge.keep_limits()`):
    once the agent has unwound, `sandbox_agent_bridge` raises the combined
    error of the kept limits, so their owners (`run()`, or the sample) handle
    them, as for a native agent. A limit only in an exception's cause or
    context is not kept: it was handled, or replaced by the error that
    escaped (a refusal reduced from a response filter's group, a
    `ResponseFilterError`, a fallback's provider error), which takes its own
    route. A group of only limits and refusals led by a refusal fails the
    sample with it, as a response filter's group does. Other errors in a
    group whose limits are kept are logged, as for any error forwarded with
    no HTTP status.

    Each request first runs the pre-dispatch check, so a reached token, cost
    or turn limit refuses it and is kept. Once a limit is kept the agent is
    ending, so a later request (a scaffold retrying after its error reply)
    gets the kept error's reply without compaction, filter or generation,
    whatever is suspended. A request admitted before a limit was kept goes
    on: each of its provider calls refuses a reached token, cost or turn
    limit on its own path before dispatch.
    """

    async def generate_forwarding_errors(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        try:
            _check_limits_before_dispatch()
            if bridge.generation_limit is not None:
                return {
                    PROVIDER_ERROR_KEY: cast(
                        JsonValue, provider_error_payload(bridge.generation_limit)
                    )
                }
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
                bridge.keep_limits(control)
                kept = bridge.generation_limit
                assert kept is not None
                _warn_other_errors(ex)
                return {
                    PROVIDER_ERROR_KEY: cast(JsonValue, provider_error_payload(kept))
                }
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


def _first_control(ex: Exception) -> LimitExceededError | ModelRefusalError | None:
    """The limits to keep, or refusal to fail with, for a failed generation.

    The combined error of the limits in `ex` and its group members, except
    that a group of only limits and refusals that holds a limit counts as its
    first leaf, depth first in order, or as the combined error of its limits
    when that leaf is a limit, as `_apply_response_filter` reduces a response
    filter's group.
    """
    if isinstance(ex, ExceptionGroup):
        control, rest = ex.split((LimitExceededError, ModelRefusalError))
        if (
            control is not None
            and rest is None
            and control.subgroup(LimitExceededError) is not None
        ):
            return cast(
                LimitExceededError | ModelRefusalError, first_or_combined_limit(ex)
            )
    return combined_limit_error(ex)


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
            "generate_alpha_search": _forward_provider_errors(
                generate_alpha_search(web_search, bridge), bridge
            ),
            "generate_anthropic": _forward_provider_errors(
                generate_anthropic(web_search, code_execution, bridge), bridge
            ),
            "generate_google": _forward_provider_errors(
                generate_google(web_search, code_execution, bridge), bridge
            ),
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


def generate_alpha_search(
    web_search: WebSearchProviders | None,
    bridge: SandboxAgentBridge,
) -> GenerateMethod:
    async def generate(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        return await inspect_alpha_search_request(
            json_data,
            filter_sandbox_client_headers(headers, bridge.forward_client_headers),
            web_search,
            bridge,
        )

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

    Once the bridge has kept a limit, a request runs no tool and is answered
    with a tool error naming the kept limit.
    """

    async def execute(server: str, tool: str, arguments: JsonValue) -> JsonValue:
        return await execute_host_tool(bridge, server, tool, arguments)

    return execute
