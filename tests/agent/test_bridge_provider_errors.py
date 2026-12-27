"""Host-side tests for agent-bridge provider-error forwarding.

Covers the pieces that let the sandbox model proxy forward a provider error
instead of crashing: the `ModelGenerateError` wrapper (which preserves the
provider HTTP status), the `status_code_of` / `provider_error_payload`
extractors, and the `service.py` wrapper that turns an exception into a
`PROVIDER_ERROR_KEY` result.
"""

from __future__ import annotations

import ast
from collections.abc import Awaitable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Literal, NamedTuple, cast
from unittest.mock import AsyncMock

import anyio
import httpx2
import pytest
from anthropic import APIStatusError
from pydantic import JsonValue
from test_helpers.service_dispatch import (
    REQUEST_FILE,
    REQUEST_ID,
    dispatching_service,
)
from test_helpers.utils import skip_if_trio

import inspect_ai
from inspect_ai import Task, eval
from inspect_ai._sentinel._sidecar._endpoint import SentinelProxyError
from inspect_ai._sentinel._sidecar._lookup import (
    SidecarNotJudgedError,
    UnfinishedCallError,
)
from inspect_ai._util.exception import SampleRefusedError, TerminateSampleError
from inspect_ai._util.http import status_code_of
from inspect_ai._util.registry import _registry
from inspect_ai.agent import Agent, agent, run
from inspect_ai.agent._agent import AgentState
from inspect_ai.agent._bridge import bridge as bridge_module
from inspect_ai.agent._bridge import util as bridge_util
from inspect_ai.agent._bridge._errors import (
    CONTEXT_LENGTH_EXCEEDED_CODE,
    CONTEXT_LENGTH_EXCEEDED_MESSAGE,
    PROVIDER_ERROR_KEY,
    BridgeContextLengthError,
    ResponseFilterError,
    provider_error_payload,
)
from inspect_ai.agent._bridge.sandbox import bridge as sandbox_bridge_module
from inspect_ai.agent._bridge.sandbox import host_tool as host_tool_module
from inspect_ai.agent._bridge.sandbox import service as bridge_service
from inspect_ai.agent._bridge.sandbox.bridge import sandbox_agent_bridge
from inspect_ai.agent._bridge.sandbox.service import (
    GenerateMethod,
    _forward_provider_errors,
)
from inspect_ai.agent._bridge.sandbox.types import SandboxAgentBridge
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.dataset import Sample
from inspect_ai.event import Event, ModelEvent, SampleLimitEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log import EvalSample
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageUser,
    CompactionNative,
    CompactionStrategy,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
    get_model,
)
from inspect_ai.model import _model as model_module
from inspect_ai.model._call_tools import validate_tool_input
from inspect_ai.model._model import (
    GenerateInput,
    Model,
    ModelAPI,
    ModelGenerateError,
    ModelGenerateFilter,
    ModelRefusalError,
    ModelResponseFilter,
    _check_limits_before_dispatch,
)
from inspect_ai.model._model_data.model_data import ModelCost, ModelInfo
from inspect_ai.model._model_info import clear_model_info_cache, set_model_info
from inspect_ai.model._providers import mockllm
from inspect_ai.model._providers.anthropic import (
    _ANTHROPIC_ERROR_TYPE_STATUS,
    AnthropicAPI,
    _normalize_stream_error,
    _UnclassifiedStreamError,
)
from inspect_ai.model._registry import modelapi
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import Tool, ToolChoice, ToolDef, ToolError, ToolInfo
from inspect_ai.tool._tools._code_execution import CodeExecutionProviders
from inspect_ai.tool._tools._web_search._web_search import WebSearchProviders
from inspect_ai.util import (
    cost_limit,
    message_limit,
    suspend_limits,
    suspend_turn_limit,
    time_limit,
    token_limit,
    turn_limit,
)
from inspect_ai.util._limit import (
    Limit,
    LimitExceededError,
    UnmeteredCallError,
    check_cost_limit,
    check_token_limit,
    record_model_cost,
    record_model_usage,
    sample_limits,
)
from inspect_ai.util._sandbox.service import SandboxService, find_control_flow


class _ProviderError(Exception):
    """Stand-in for an SDK exception exposing a `.status_code`."""

    def __init__(self, message: str, status_code: int | None) -> None:
        super().__init__(message)
        self.status_code = status_code


# ---------- status_code_of ----------


def test_status_code_of_reads_status_code_attr() -> None:
    assert status_code_of(_ProviderError("rate limited", 429)) == 429


def test_status_code_of_reads_code_attr() -> None:
    # google-genai APIError exposes the HTTP status as `.code`
    class _GoogleError(Exception):
        code = 503

    assert status_code_of(_GoogleError()) == 503


def test_status_code_of_reads_model_generate_error() -> None:
    ex = ModelGenerateError("debug", status_code=400)
    assert status_code_of(ex) == 400


def test_status_code_of_returns_none_when_absent() -> None:
    assert status_code_of(ValueError("boom")) is None
    # non-int attrs are ignored
    assert status_code_of(_ProviderError("x", 0)) == 0  # falsy-but-valid status


def _anthropic_stream_error(error_type: str, message: str) -> APIStatusError:
    """Build the SDK's generic exception for an SSE error event."""
    return APIStatusError(
        message,
        response=httpx2.Response(
            status_code=200,
            request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
        ),
        body={"type": "error", "error": {"type": error_type, "message": message}},
    )


def test_status_code_of_preserves_declared_stream_response_status() -> None:
    """Generic HTTP extraction must not interpret provider-specific error bodies."""
    assert (
        status_code_of(
            _anthropic_stream_error("invalid_request_error", "provider said 400")
        )
        == 200
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error_type", "status", "retry"),
    [
        ("invalid_request_error", 400, False),
        ("billing_error", 402, False),
        ("conflict_error", 409, False),
        ("rate_limit_error", 429, True),
        ("timeout_error", 504, True),
        ("overloaded_error", 529, True),
        # a type the provider cannot classify: reported as a 500, not retried
        ("some_future_error", 500, False),
    ],
)
async def test_anthropic_stream_error_is_normalized_for_retry(
    monkeypatch: pytest.MonkeyPatch, error_type: str, status: int, retry: bool
) -> None:
    """SSE errors must use their actual status before retry classification."""
    message = f"provider said {status}"
    api = AnthropicAPI(model_name="claude-test", api_key="test-key")

    async def fail_request(*args: object, **kwargs: object) -> object:
        raise _anthropic_stream_error(error_type, message)

    monkeypatch.setattr(api, "_perform_request_and_continuations", fail_request)

    with pytest.raises(APIStatusError) as exc_info:
        await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(max_tokens=8),
        )

    assert exc_info.value.status_code == status
    assert exc_info.value.message == message
    assert isinstance(exc_info.value, _UnclassifiedStreamError) is (
        error_type not in _ANTHROPIC_ERROR_TYPE_STATUS
    )
    assert bool(api.should_retry(exc_info.value)) is retry


def _dict_literal(source: Path, name: str) -> dict[int, str]:
    """Read the module-level `{int: str}` literal named `name` in `source`."""
    tree = ast.parse(source.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
        if name in targets:
            literal = ast.literal_eval(node.value)
            assert isinstance(literal, dict), f"{name} in {source} is not a dict"
            return {int(status): str(kind) for status, kind in literal.items()}
    raise AssertionError(
        f"{name} not found in {source}; the table was renamed or moved"
    )


def test_every_recognized_error_type_survives_the_proxy_round_trip() -> None:
    """An error type the provider decodes must come back out of the proxy unchanged.

    `_normalize_stream_error` turns a mid-stream provider error body into an HTTP
    status, and the proxy turns that status back into an Anthropic error body. On
    the streaming route the status is already 200 by the time the error is known,
    so the error `type` in that body is the client's only machine-readable signal:
    a type the host recognizes but the proxy cannot invert degrades to `api_error`,
    reclassifying a client error (a 409 conflict) as a server one.

    The proxy ships in `inspect_sandbox_tools`, a separate distribution that
    deliberately does not depend on `inspect_ai`, so neither side can import the
    other's table. Reading its literal is therefore the only way to hold the two
    halves together in one assertion, and it is worth holding: iterating the
    provider's own table means the next status added there fails here until the
    proxy learns it.
    """
    proxy_source = (
        Path(inspect_ai.__file__).parents[1]
        / "inspect_sandbox_tools"
        / "src"
        / "inspect_sandbox_tools"
        / "_agent_bridge"
        / "proxy.py"
    )
    if not proxy_source.is_file():
        pytest.skip(
            f"no sibling inspect_sandbox_tools source at {proxy_source} (not a "
            "src-layout checkout)"
        )
    proxy_types = _dict_literal(proxy_source, "_ANTHROPIC_ERROR_TYPES")

    lost: dict[str, str] = {}
    for error_type, status in _ANTHROPIC_ERROR_TYPE_STATUS.items():
        ex = _normalize_stream_error(_anthropic_stream_error(error_type, "x"))
        assert not isinstance(ex, _UnclassifiedStreamError), error_type
        derived = status_code_of(ex)
        assert derived == status, f"{error_type} derived {derived}, expected {status}"
        returned = proxy_types.get(derived, "api_error")
        if returned != error_type:
            lost[error_type] = returned

    assert lost == {}, (
        "these error types do not survive the round trip through the proxy, so a "
        f"streaming client sees the wrong classification: {lost}"
    )

    # And the other direction: a status the proxy can name must be one the
    # provider derives, or the proxy carries a classification nothing produces
    # and a type dropped from the provider table goes unnoticed above.
    unproduced = {
        status: kind
        for status, kind in proxy_types.items()
        if kind not in _ANTHROPIC_ERROR_TYPE_STATUS
        or _ANTHROPIC_ERROR_TYPE_STATUS[kind] != status
    }
    assert unproduced == {}, (
        "the proxy names these statuses but the provider table does not derive "
        f"them, so the two tables have drifted: {unproduced}"
    )


def test_unknown_stream_error_type_is_a_server_error_not_a_success() -> None:
    # An SSE error event whose type this provider does not know is still an
    # error the provider reported. It must not keep the stream's 200: the bridge
    # would forward it as a success and a client would read the envelope as a
    # (malformed) reply instead of raising. The 500 is for reporting only: an
    # error nobody classified is not known to be transient, so it is not
    # retried (before normalization it kept the 200 and was not retried either).
    api = AnthropicAPI(model_name="claude-test", api_key="test-key")
    raw = _anthropic_stream_error("some_future_error", "provider said no")
    ex = _normalize_stream_error(raw)
    assert isinstance(ex, _UnclassifiedStreamError)
    assert ex.status_code == 500
    assert ex.message == "provider said no"
    assert provider_error_payload(ex)["status"] == 500
    assert bool(api.should_retry(ex)) is False
    # the SDK's own exception, which the raised one chains to, is not left
    # half-rewritten: its status agrees with the response it shares
    assert raw.status_code == raw.response.status_code == 500


def test_unclassified_stream_error_still_retries_on_overload_text() -> None:
    # The message-text fallback predates normalization and still applies: a
    # mid-stream error the table cannot classify whose text says the provider
    # is overloaded is transient, exactly as it was when it carried a 200.
    api = AnthropicAPI(model_name="claude-test", api_key="test-key")
    ex = _anthropic_stream_error("some_future_error", "Overloaded, try later")
    decision = api.should_retry(ex)
    assert not isinstance(decision, bool)
    assert decision.kind == "transient"


@pytest.mark.parametrize(
    ("body", "retry"),
    [
        pytest.param("event: error\ndata: not json", False, id="undecodable-string"),
        # the message-text fallback still reads the raw body, as it always has
        pytest.param(
            {"type": "error", "error": "overloaded"}, True, id="error-not-a-mapping"
        ),
        pytest.param({"type": "error"}, False, id="no-error-member"),
        pytest.param(None, False, id="no-body"),
    ],
)
def test_malformed_stream_error_is_a_server_error_not_a_success(
    body: object, retry: bool
) -> None:
    # The SDK raised, so the provider failed the request; whatever shape the
    # event data took, a 200 must not survive normalization. The body stays as
    # captured so the operator can still see what the provider sent. The 500 is
    # for reporting, not a transient-failure claim: retry classification is what
    # it was when the error carried a 200 (only the text fallback can retry it).
    ex = _normalize_stream_error(
        APIStatusError(
            "mid-stream error",
            response=httpx2.Response(
                status_code=200,
                request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
            ),
            body=body,
        )
    )
    assert isinstance(ex, _UnclassifiedStreamError)
    assert ex.status_code == 500
    assert ex.body == body
    assert provider_error_payload(ex)["status"] == 500
    api = AnthropicAPI(model_name="claude-test", api_key="test-key")
    assert bool(api.should_retry(ex)) is retry


def test_stream_rate_limit_outranks_an_overloaded_message() -> None:
    # The provider's own classification wins over message text: a
    # rate_limit_error whose message mentions overload is a rate limit, the
    # one kind adaptive concurrency acts on, not a generic transient failure.
    api = AnthropicAPI(model_name="claude-test", api_key="test-key")
    ex = _anthropic_stream_error("rate_limit_error", "overloaded, slow down")
    decision = api.should_retry(ex)
    assert not isinstance(decision, bool)
    assert decision.kind == "rate_limit"


# ---------- ModelGenerateError ----------


def test_model_generate_error_is_runtime_error_and_carries_fields() -> None:
    ex = ModelGenerateError(
        "verbose debug message",
        status_code=400,
        provider_message="Could not process image",
    )
    assert isinstance(ex, RuntimeError)
    assert ex.status_code == 400
    assert ex.provider_message == "Could not process image"
    # the human-readable message stays the verbose debug string
    assert str(ex) == "verbose debug message"


# ---------- provider_error_payload ----------


def test_provider_error_payload_prefers_provider_message() -> None:
    ex = ModelGenerateError(
        "verbose debug", status_code=400, provider_message="clean provider message"
    )
    assert provider_error_payload(ex) == {
        "status": 400,
        "message": "clean provider message",
    }


def test_provider_error_payload_raw_sdk_exception() -> None:
    assert provider_error_payload(_ProviderError("rate limited", 429)) == {
        "status": 429,
        "message": "rate limited",
    }


def test_provider_error_payload_bare_exception() -> None:
    assert provider_error_payload(ValueError("boom")) == {
        "status": None,
        "message": "boom",
    }


@pytest.mark.parametrize("via_cause", [False, True], ids=("last_attempt", "cause"))
def test_provider_error_payload_unwraps_openai_retry_error(
    via_cause: bool,
) -> None:
    """A retried OpenAI failure retains its provider-native error body."""
    import httpx2
    from openai import RateLimitError
    from tenacity import Future, RetryError

    message = "You have no credits remaining..."
    body = {
        "message": message,
        "type": "insufficient_quota",
        "code": "credit_balance_exhausted",
    }
    provider_error = RateLimitError(
        message=message,
        response=httpx2.Response(
            429,
            request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
        ),
        body=body,
    )
    attempt = Future(1)
    if via_cause:
        retry_error = RetryError(attempt)
        retry_error.__cause__ = provider_error
    else:
        attempt.set_exception(provider_error)
        retry_error = RetryError(attempt)

    assert provider_error_payload(retry_error) == {
        "status": 429,
        "message": message,
        "body": body,
    }


def test_provider_error_payload_handles_retry_error_with_successful_attempt() -> None:
    """A RetryError with no underlying exception retains generic formatting."""
    from tenacity import Future, RetryError

    attempt = Future(1)
    attempt.set_result(None)
    retry_error = RetryError(attempt)

    assert provider_error_payload(retry_error) == {
        "status": None,
        "message": str(retry_error),
    }


@pytest.mark.timeout(10)
def test_provider_error_payload_ends_on_a_cause_cycle() -> None:
    outer = RuntimeError("outer")
    inner = ValueError("inner")
    outer.__cause__ = inner
    inner.__cause__ = outer

    assert provider_error_payload(outer) == {"status": None, "message": "outer"}


# ---------- _forward_provider_errors (service.py) ----------


def _bridge(
    forward_client_headers: dict[str, list[str]] | None = None,
) -> SandboxAgentBridge:
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        forward_client_headers=forward_client_headers,
    )


async def test_forward_provider_errors_passes_success_through() -> None:
    async def ok(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        return {"id": "x", "choices": []}

    wrapped = _forward_provider_errors(ok, _bridge())
    assert await wrapped({}) == {"id": "x", "choices": []}


async def test_forward_provider_errors_returns_marker_on_exception() -> None:
    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise ModelGenerateError(
            "debug", status_code=503, provider_message="overloaded"
        )

    wrapped = _forward_provider_errors(boom, _bridge())
    result = await wrapped({})
    assert result == {PROVIDER_ERROR_KEY: {"status": 503, "message": "overloaded"}}


async def test_forward_provider_errors_warns_on_non_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error with no recoverable status (likely our own bug) is logged."""
    warnings: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        bridge_service.logger, "warning", lambda *a, **k: warnings.append((a, k))
    )

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise ValueError("our own translation bug")

    result = await _forward_provider_errors(boom, _bridge())({})
    assert result == {
        PROVIDER_ERROR_KEY: {"status": None, "message": "our own translation bug"}
    }
    assert len(warnings) == 1


async def test_forward_provider_errors_no_warn_on_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuine provider error (carries a status) is forwarded without warning."""
    warnings: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        bridge_service.logger, "warning", lambda *a, **k: warnings.append((a, k))
    )

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise ModelGenerateError("debug", status_code=503, provider_message="x")

    result = await _forward_provider_errors(boom, _bridge())({})
    assert result == {PROVIDER_ERROR_KEY: {"status": 503, "message": "x"}}
    assert warnings == []


class _SandboxCompletion:
    def model_dump(self, *, mode: str, warnings: bool) -> dict[str, JsonValue]:
        return {"id": "completion"}


async def test_sandbox_generation_filters_and_forwards_client_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received_headers: list[dict[str, str] | None] = []

    async def request(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None,
        bridge: SandboxAgentBridge,
    ) -> _SandboxCompletion:
        received_headers.append(headers)
        return _SandboxCompletion()

    monkeypatch.setattr(bridge_service, "inspect_completions_api_request", request)
    generate = bridge_service.generate_completions(
        _bridge({"anthropic-beta": ["code-execution-2025-08-25"]})
    )

    await generate(
        {"model": "inspect"},
        {
            "authorization": "Bearer secret",
            "anthropic-beta": "code-execution-2025-08-25",
            "x-claude-code-agent-id": "toolu_x",
        },
    )

    assert received_headers == [{"anthropic-beta": "code-execution-2025-08-25"}]


async def test_sandbox_responses_filters_and_forwards_client_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received_headers: list[dict[str, str] | None] = []

    async def request(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None,
        web_search: WebSearchProviders,
        code_execution: CodeExecutionProviders,
        bridge: SandboxAgentBridge,
    ) -> _SandboxCompletion:
        received_headers.append(headers)
        return _SandboxCompletion()

    monkeypatch.setattr(bridge_service, "inspect_responses_api_request", request)
    generate = bridge_service.generate_responses(
        cast(WebSearchProviders, None),
        cast(CodeExecutionProviders, None),
        _bridge({"anthropic-beta": ["code-execution-2025-08-25"]}),
    )

    await generate(
        {"model": "inspect"},
        {
            "authorization": "Bearer secret",
            "anthropic-beta": "code-execution-2025-08-25",
            "x-claude-code-agent-id": "toolu_x",
        },
    )

    assert received_headers == [{"anthropic-beta": "code-execution-2025-08-25"}]


async def test_sandbox_anthropic_filters_and_forwards_client_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received_headers: list[dict[str, str] | None] = []

    async def request(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None,
        web_search: WebSearchProviders,
        code_execution: CodeExecutionProviders,
        bridge: SandboxAgentBridge,
    ) -> _SandboxCompletion:
        received_headers.append(headers)
        return _SandboxCompletion()

    monkeypatch.setattr(bridge_service, "inspect_anthropic_api_request", request)
    generate = bridge_service.generate_anthropic(
        cast(WebSearchProviders, None),
        cast(CodeExecutionProviders, None),
        _bridge({"anthropic-beta": ["code-execution-2025-08-25"]}),
    )

    await generate(
        {"model": "inspect"},
        {
            "authorization": "Bearer secret",
            "anthropic-beta": "code-execution-2025-08-25",
            "x-claude-code-agent-id": "toolu_x",
        },
    )

    assert received_headers == [{"anthropic-beta": "code-execution-2025-08-25"}]


async def test_sandbox_anthropic_forwards_only_allowed_client_betas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client headers reach the host request only when the eval author lists them."""
    bridge_module._logged_client_header_drops.clear()
    received_headers: list[dict[str, str] | None] = []

    async def request(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None,
        web_search: WebSearchProviders,
        code_execution: CodeExecutionProviders,
        bridge: SandboxAgentBridge,
    ) -> _SandboxCompletion:
        received_headers.append(headers)
        return _SandboxCompletion()

    monkeypatch.setattr(bridge_service, "inspect_anthropic_api_request", request)
    client_headers = {
        "accept-encoding": "gzip, br",
        "anthropic-beta": "allowed-beta-2026-01-01,unlisted-beta-2026-01-01",
    }

    # default: the sandboxed client cannot choose any beta
    default_generate = bridge_service.generate_anthropic(
        cast(WebSearchProviders, None),
        cast(CodeExecutionProviders, None),
        _bridge(),
    )
    await default_generate({"model": "inspect"}, client_headers)

    # listed betas are forwarded, the others are dropped
    listed_generate = bridge_service.generate_anthropic(
        cast(WebSearchProviders, None),
        cast(CodeExecutionProviders, None),
        _bridge({"anthropic-beta": ["allowed-beta-2026-01-01"]}),
    )
    await listed_generate({"model": "inspect"}, client_headers)

    assert received_headers == [
        {"accept-encoding": "gzip, br"},
        {"accept-encoding": "gzip, br", "anthropic-beta": "allowed-beta-2026-01-01"},
    ]
    assert [
        m for m in bridge_module._logged_client_header_drops if "unlisted-beta" in m
    ] == [
        "Agent bridge dropped 'unlisted-beta-2026-01-01' from the sandboxed "
        "agent's 'anthropic-beta' header. To forward it, add it to "
        "sandbox_agent_bridge(forward_client_headers=...)."
    ]


def test_sandbox_bridge_validates_forward_client_headers() -> None:
    """Invalid allowlists fail when the bridge is constructed."""
    with pytest.raises(TypeError, match="forward_client_headers"):
        _bridge({"anthropic-beta": cast(list[str], "context-1m-2025-08-07")})
    with pytest.raises(ValueError, match="Authorization"):
        _bridge({"Authorization": ["Bearer x"]})


async def test_sandbox_google_generation_accepts_service_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def request(
        json_data: dict[str, JsonValue],
        web_search: WebSearchProviders,
        code_execution: CodeExecutionProviders,
        bridge: SandboxAgentBridge,
    ) -> dict[str, JsonValue]:
        return {"id": "completion"}

    monkeypatch.setattr(bridge_service, "inspect_google_api_request", request)
    generate = bridge_service.generate_google(
        cast(WebSearchProviders, None),
        cast(CodeExecutionProviders, None),
        cast(SandboxAgentBridge, None),
    )

    result = await generate({"model": "inspect"}, {"x-claude-code-agent-id": "toolu_x"})

    assert result == {"id": "completion"}


def _refusal() -> ModelRefusalError:
    return ModelRefusalError(
        ModelOutput.from_content(
            model="mockllm/model", content="No.", stop_reason="content_filter"
        ),
        "mockllm/model",
    )


@pytest.mark.parametrize(
    "make_error",
    [
        pytest.param(_refusal, id="refusal"),
        pytest.param(
            lambda: ResponseFilterError("ValueError: filter is broken"),
            id="response_filter",
        ),
        pytest.param(
            lambda: SampleRefusedError("The sidecar's tasks folder lacks it."),
            id="sidecar_refused_sample",
        ),
        pytest.param(
            lambda: SidecarNotJudgedError("The sidecar lost the sample."),
            id="sidecar_not_judged",
        ),
        pytest.param(
            lambda: SentinelProxyError("The sidecar couldn't register it."),
            id="sidecar_registration_failed",
        ),
        pytest.param(
            lambda: UnfinishedCallError("A later request of the call was paused."),
            id="sidecar_call_unfinished",
        ),
        pytest.param(
            lambda: UnmeteredCallError("No cost data for 'mockllm/model'."),
            id="unmetered_call",
        ),
    ],
)
async def test_forward_provider_errors_signals_sample_failure_to_bridge(
    monkeypatch: pytest.MonkeyPatch, make_error: Callable[[], Exception]
) -> None:
    """An error that must end the sample does so via the bridge, not via a raise.

    Covers a fail_on_refusal refusal and a `ResponseFilterError`. The sandbox
    service dispatcher would turn a re-raise into an RPC error, so the wrapper
    hands the error to `bridge.request_fail` (raised on the agent's side by the
    bridge's monitor task) and still answers the scaffold with a provider error
    payload. It is not logged as a non-provider error, since the sample error is
    the report.
    """
    warnings: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        bridge_service.logger, "warning", lambda *a, **k: warnings.append((a, k))
    )
    error = make_error()

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise error

    bridge = _bridge()
    result = await _forward_provider_errors(boom, bridge)({})
    assert result == {PROVIDER_ERROR_KEY: {"status": None, "message": str(error)}}
    assert bridge._failure_requested.is_set()
    assert bridge._failure is error
    assert warnings == []


@pytest.mark.parametrize("unmetered_first", [True, False], ids=["first", "second"])
async def test_forward_provider_errors_fails_the_sample_on_an_unmetered_call_beside_a_limit(
    unmetered_first: bool,
) -> None:
    """An unpriced model's refusal in a group with a limit fails the sample, in either order.

    The limit beside it is not recorded.
    """
    unmetered = UnmeteredCallError("No cost data for 'mockllm/model'.")
    limit = LimitExceededError("message", value=2, limit=1)
    members: list[Exception] = (
        [unmetered, limit] if unmetered_first else [limit, unmetered]
    )

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise ExceptionGroup("generations", members)

    bridge = _bridge()
    result = await _forward_provider_errors(boom, bridge)({})
    assert result == {PROVIDER_ERROR_KEY: {"status": None, "message": str(unmetered)}}
    assert bridge._failure_requested.is_set()
    assert bridge._failure is unmetered
    assert bridge.generation_limit is None


async def test_forward_provider_errors_records_a_limit_and_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A limit is answered with an error reply and recorded for the bridge to raise.

    `sandbox_agent_bridge` raises it once the agent has unwound, so the scope
    that applied it handles it. The bridge's monitor is not signalled, and
    nothing is logged.
    """
    warnings: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        bridge_service.logger, "warning", lambda *a, **k: warnings.append((a, k))
    )
    error = LimitExceededError("message", value=2, limit=1)

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise error

    bridge = _bridge()
    result = await _forward_provider_errors(boom, bridge)({})
    assert result == {PROVIDER_ERROR_KEY: {"status": None, "message": str(error)}}
    assert bridge.generation_limit is error
    assert not bridge._failure_requested.is_set()
    assert warnings == []


async def test_forward_provider_errors_logs_other_errors_beside_a_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Other errors in a group whose limits are kept are logged with their traceback.

    The limit is still kept and answered with its own error reply.
    """
    warnings: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        bridge_service.logger, "warning", lambda *a, **k: warnings.append((a, k))
    )
    error = LimitExceededError("message", value=2, limit=1)
    bug = RuntimeError("judge bug")
    group = ExceptionGroup("judges", [error, bug])

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        raise group

    bridge = _bridge()
    result = await _forward_provider_errors(boom, bridge)({})
    assert result == {PROVIDER_ERROR_KEY: {"status": None, "message": str(error)}}
    kept = bridge.generation_limit
    assert kept is not None and kept.limits == [error]
    assert not bridge._failure_requested.is_set()
    [(args, kwargs)] = warnings
    logged = kwargs["exc_info"]
    assert isinstance(logged, ExceptionGroup) and logged.exceptions == (bug,)
    assert logged.__traceback__ is not None


def _raising_together(errors: list[LimitExceededError]) -> GenerateMethod:
    """A generate that raises `errors` in order, once every request has entered it."""
    entered = 0
    all_entered = anyio.Event()

    async def over_limit(
        json_data: dict[str, JsonValue], headers: dict[str, str] | None = None
    ) -> dict[str, JsonValue]:
        nonlocal entered
        entered += 1
        if entered == len(errors):
            all_entered.set()
        await all_entered.wait()
        raise errors.pop(0)

    return over_limit


async def _forward_together(
    forward: GenerateMethod, count: int
) -> list[dict[str, JsonValue]]:
    """Make `count` overlapping requests through `forward`; each gets an error reply.

    Returns the replies in the order they were made.
    """
    replies: list[dict[str, JsonValue]] = []

    async def request() -> None:
        replies.append(await forward({}))

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            for _ in range(count):
                tg.start_soon(request)
    assert len(replies) == count
    assert all(PROVIDER_ERROR_KEY in reply for reply in replies)
    return replies


async def test_forward_provider_errors_answers_later_requests_with_the_recorded_limit() -> (
    None
):
    """A request after a limit is recorded gets that limit's error reply without generating."""
    calls = 0

    async def over_limit(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise LimitExceededError("message", value=2, limit=1)

    bridge = _bridge()
    forward = _forward_provider_errors(over_limit, bridge)
    replies = [await forward({}) for _ in range(3)]
    assert calls == 1
    assert replies[1:] == replies[:1] * 2
    assert all(PROVIDER_ERROR_KEY in reply for reply in replies)


@pytest.mark.parametrize("budget", ["token", "cost"])
async def test_forward_provider_errors_adds_a_limit_reached_at_entry_to_the_kept_ones(
    budget: str,
) -> None:
    """A limit reached since a limit was kept joins it at the next request's entry.

    The first request crosses an inner limit, which is kept. Another call
    then uses the rest of the enclosing limit. The next request's pre-dispatch
    check raises the enclosing limit, which is kept beside the inner one, and
    the request is answered with both without generating.
    """
    calls = 0
    outer_limit: Limit
    inner_limit: Limit
    if budget == "token":
        outer_limit, inner_limit = token_limit(10), token_limit(5)

        def spend(amount: int) -> None:
            record_model_usage(ModelUsage(total_tokens=amount))

        check = check_token_limit
    else:
        outer_limit, inner_limit = cost_limit(0.010), cost_limit(0.005)

        def spend(amount: int) -> None:
            record_model_cost(amount / 1000)

        check = check_cost_limit

    async def generate(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        spend(7)
        check()
        return {}

    with outer_limit as outer, inner_limit as inner:
        bridge = _bridge()
        forward = _forward_provider_errors(generate, bridge)
        assert PROVIDER_ERROR_KEY in await forward({})
        assert bridge.generation_limit is not None
        assert bridge.generation_limit.source is inner
        # another call in the enclosing limit's scope
        spend(4)
        reply = await forward({})
    assert calls == 1
    kept = bridge.generation_limit
    assert kept is not None and kept.source is outer
    assert [error.source for error in kept.limits] == [outer, inner]
    assert reply[PROVIDER_ERROR_KEY] == provider_error_payload(kept)


@pytest.mark.parametrize("suspend", ["turn", "all"])
async def test_forward_provider_errors_stops_an_admitted_request_by_its_reached_limit(
    suspend: str,
) -> None:
    """An admitted request whose own generation reaches a turn limit makes no further call of its own.

    Its generation is the last the turn limit allows, so the turn limit is
    reached while the request runs. A policy call with turn limits (or all
    limits) suspended, as an approver, reviewer or sentinel makes, still runs.
    The request's next ordinary call is refused before dispatch, and the turn
    limit is kept.
    """
    calls = 0

    def outputs(*args: Any) -> ModelOutput:
        nonlocal calls
        calls += 1
        return ModelOutput.from_content(model="mockllm/model", content="hi")

    model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
    bridge = _bridge()

    async def generate(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        await model.generate("Say hi.")
        with suspend_turn_limit() if suspend == "turn" else suspend_limits():
            await model.generate("Approve this call.")
        await model.generate("Say hi again.")
        return {}

    with turn_limit(1) as limit:
        reply = await _forward_provider_errors(generate, bridge)({})
    assert calls == 2
    kept = bridge.generation_limit
    assert kept is not None and kept.source is limit
    assert reply == {PROVIDER_ERROR_KEY: provider_error_payload(kept)}


async def test_forward_provider_errors_lets_an_admitted_request_finish_after_a_kept_limit() -> (
    None
):
    """A request admitted before a limit was kept still generates; the next is refused.

    A concurrent request keeps a message limit, which no node on this
    request's path has reached, so its generation is made. A request after
    it gets the kept limit's error reply without generating.
    """
    calls = 0

    def outputs(*args: Any) -> ModelOutput:
        nonlocal calls
        calls += 1
        return ModelOutput.from_content(model="mockllm/model", content="hi")

    model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
    bridge = _bridge()
    kept = LimitExceededError("message", value=3, limit=2)

    async def generate(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        # kept for a concurrent request
        bridge.keep_limits(kept)
        await model.generate("Say hi.")
        return {"id": "x"}

    forward = _forward_provider_errors(generate, bridge)
    assert await forward({}) == {"id": "x"}
    assert await forward({}) == {PROVIDER_ERROR_KEY: provider_error_payload(kept)}
    assert calls == 1
    assert bridge.generation_limit is kept


@pytest.mark.parametrize("kept_by", ["sibling", "raised"])
async def test_forward_provider_errors_lets_an_admitted_request_generate_past_a_limit_off_its_path(
    kept_by: str,
) -> None:
    """An admitted request generates while no limit on its own path is reached.

    While the request waits, a concurrent request reaches a token limit,
    which is kept: with `sibling`, a limit only the concurrent request's path
    has; with `raised`, one both share, whose budget is then raised above
    what has been used. The admitted request's generation is made. A fresh
    request then gets the kept error reply without generating.
    """
    calls = 0

    def outputs(*args: Any) -> ModelOutput:
        nonlocal calls
        calls += 1
        return ModelOutput.from_content(model="mockllm/model", content="hi")

    model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
    bridge = _bridge()
    waiting = anyio.Event()
    kept_limit = anyio.Event()

    async def generate(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        if json_data.get("admitted"):
            waiting.set()
            with anyio.fail_after(10):
                await kept_limit.wait()
            await model.generate("Say hi.")
            return {"id": "x"}
        record_model_usage(ModelUsage(total_tokens=7))
        check_token_limit()
        return {}

    forward = _forward_provider_errors(generate, bridge)
    replies: list[dict[str, JsonValue]] = []

    async def admitted() -> None:
        replies.append(await forward({"admitted": True}))

    shared = token_limit(5 if kept_by == "raised" else 50)

    async def concurrent() -> None:
        with anyio.fail_after(10):
            await waiting.wait()
        source: Limit = shared
        if kept_by == "sibling":
            with token_limit(5) as source:
                assert PROVIDER_ERROR_KEY in await forward({})
        else:
            assert PROVIDER_ERROR_KEY in await forward({})
            shared.limit = 100
        kept = bridge.generation_limit
        assert kept is not None and kept.source is source
        kept_limit.set()

    with shared:
        async with anyio.create_task_group() as tg:
            tg.start_soon(admitted)
            tg.start_soon(concurrent)
        fresh = await forward({"admitted": True})
    kept = bridge.generation_limit
    assert kept is not None
    assert replies == [{"id": "x"}]
    assert fresh == {PROVIDER_ERROR_KEY: provider_error_payload(kept)}
    assert calls == 1


async def test_forward_provider_errors_refuses_a_fresh_request_after_a_kept_message_limit() -> (
    None
):
    """A request with a shorter prompt is refused once a message limit is kept.

    The first request's three-message prompt reaches `message_limit(2)`,
    which is kept. A fresh one-message request, which the limit would allow,
    gets the kept limit's error reply with no provider call, also with every
    limit suspended.
    """
    calls = 0

    def outputs(*args: Any) -> ModelOutput:
        nonlocal calls
        calls += 1
        return ModelOutput.from_content(model="mockllm/model", content="hi")

    model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
    bridge = _model_bridge(model)
    generate = _forward_provider_errors(
        bridge_service.generate_completions(bridge), bridge
    )
    with message_limit(2) as limit:
        assert PROVIDER_ERROR_KEY in await generate(_ask_model_request(3))
        kept = bridge.generation_limit
        assert kept is not None and kept.source is limit
        reply = await generate(_ask_model_request(1))
        with suspend_limits():
            suspended = await generate(_ask_model_request(1))
    assert calls == 0
    assert reply == {PROVIDER_ERROR_KEY: provider_error_payload(kept)}
    assert suspended == reply
    assert bridge.generation_limit is kept


_ASK_MODEL = "Ask the model."

_HostToolCall = Literal["generate", "compact", "nested", "none"]


def _ask_model_request(count: int, declare: bool = True) -> dict[str, JsonValue]:
    """A chat completion request of `count` user messages, declaring `ask_model` with `declare`.

    A call to an undeclared tool denotes no host tool, so it grants no execution.
    """
    return {
        "model": "inspect",
        "messages": [{"role": "user", "content": "Use the tool."}] * count,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ask_model",
                    "description": _ASK_MODEL,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        if declare
        else [],
    }


def _model_bridge(
    model: Model,
    bridged_tools: dict[str, dict[str, Tool]] | None = None,
    require_proposal: bool = True,
) -> SandboxAgentBridge:
    """A sandbox bridge serving `model`, with `bridged_tools`."""
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools=bridged_tools or {},
        proposal_exempt_servers=set() if require_proposal else set(bridged_tools or {}),
    )


def _model_calling_tool(model: Model, call: _HostToolCall) -> Tool:
    """A host tool making one model call, or none.

    The call is a generation, a native compaction, or a generation request of
    a nested sandbox bridge, which raises the limit it records as the bridge
    does once its agent has unwound.
    """

    async def execute() -> str:
        """Ask the model.

        Returns:
            The model's answer.
        """
        if call == "generate":
            return (await model.generate("Say hi.")).completion
        if call == "compact":
            await model.compact([ChatMessageUser(content="Compact this.")], [])
        if call == "nested":
            nested = _model_bridge(model)
            await _forward_provider_errors(
                bridge_service.generate_completions(nested), nested
            )(_ask_model_request(1))
            if nested.generation_limit is not None:
                raise nested.generation_limit
        return "ran"

    return ToolDef(
        execute, name="ask_model", description=_ASK_MODEL, parameters={}
    ).as_tool()


@pytest.mark.parametrize(
    ("make_limit", "messages", "require_proposal"),
    [
        # the second request's generation is the second turn
        pytest.param(lambda: turn_limit(1), 1, True, id="turn"),
        pytest.param(lambda: turn_limit(1), 1, False, id="turn-unproposed"),
        # the second request has no room for a reply
        pytest.param(lambda: message_limit(2), 2, True, id="message"),
    ],
)
async def test_host_tool_request_is_refused_once_a_limit_is_kept(
    monkeypatch: pytest.MonkeyPatch,
    make_limit: Callable[[], Limit],
    messages: int,
    require_proposal: bool,
) -> None:
    """A host tool request runs nothing once the bridge has kept a limit.

    The first request proposes the host tool call, with arguments the tool's
    schema rejects. The second reaches the limit, which the bridge keeps. A
    request for the tool, with every limit suspended, then gets a `limit`
    tool error saying the tool was not run: neither the tool nor its input
    validation runs, and no model call is made. A proposed call uses up its
    grant, so a repeat is denied as unproposed, and it is recorded as a
    completed `ToolEvent` with the `limit` error and its proposal's id. On a
    server that requires no proposal, the tool is not declared, so nothing is
    granted, and every request gets the tool error. The kept limit is
    unchanged.
    """
    calls: list[str] = []
    ran: list[str] = []
    validated: list[JsonValue] = []
    # `ask_model` takes no arguments
    arguments: dict[str, JsonValue] = {"question": "Why?"}

    def outputs(*args: Any) -> ModelOutput:
        calls.append("generate")
        return ModelOutput.for_tool_call("mockllm/model", "ask_model", arguments)

    def validate(*args: Any, **kwargs: Any) -> Any:
        validated.append(args[0])
        return validate_tool_input(*args, **kwargs)

    monkeypatch.setattr(host_tool_module, "validate_tool_input", validate)

    async def run_tool() -> str:
        """Ask the model.

        Returns:
            The model's answer.
        """
        ran.append("ran")
        return (await model.generate("Say hi.")).completion

    init_transcript(Transcript())
    model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
    tool = ToolDef(
        run_tool, name="ask_model", description=_ASK_MODEL, parameters={}
    ).as_tool()
    bridge = _model_bridge(
        model, {"host": {"ask_model": tool}}, require_proposal=require_proposal
    )
    generate = _forward_provider_errors(
        bridge_service.generate_completions(bridge), bridge
    )
    limit = make_limit()
    with limit:
        first = _ask_model_request(1, declare=require_proposal)
        assert PROVIDER_ERROR_KEY not in await generate(first)
        later = _ask_model_request(messages, declare=require_proposal)
        assert PROVIDER_ERROR_KEY in await generate(later)
        kept = bridge.generation_limit
        assert kept is not None and kept.source is limit
        grants = list(bridge._tool_execution_grants)
        assert len(grants) == (1 if require_proposal else 0)
        generations = list(calls)

        refusal = (
            f"Tool was not run because a {kept.type} limit of {kept.limit_str} "
            "was reached."
        )
        execute = bridge_service.call_tool(bridge)
        with suspend_limits(), pytest.raises(ToolError) as refused_call:
            await execute("host", "ask_model", arguments)
        assert str(refused_call.value) == refusal
        if require_proposal:
            with pytest.raises(PermissionError, match="not proposed"):
                await execute("host", "ask_model", arguments)
        else:
            with pytest.raises(ToolError, match=refusal):
                await execute("host", "ask_model", arguments)

    assert ran == []
    assert validated == []
    assert calls == generations
    assert bridge.generation_limit is kept
    refused = [
        event
        for event in transcript().events
        if isinstance(event, ToolEvent)
        and event.error is not None
        and event.error.type == "limit"
    ]
    assert all(not event.pending for event in refused)
    assert all(event.error.message == refusal for event in refused if event.error)
    if require_proposal:
        [event] = refused
        assert event.id == grants[0].proposal.call.id
        assert event.metadata is not None
        assert event.metadata["bridge"]["grant"] == "consumed"
    else:
        assert len(refused) == 2


@pytest.mark.parametrize(
    ("kept_by", "stopped_by"),
    [
        pytest.param("message", "run", id="message"),
        pytest.param("token", "run", id="sibling-token"),
        pytest.param("message", "path", id="message-path-limit"),
    ],
)
async def test_host_tool_admitted_before_a_kept_limit_makes_its_model_calls(
    kept_by: str, stopped_by: str
) -> None:
    """A host tool running when another request keeps a limit goes on calling the model.

    Once the tool is running, a concurrent generation request keeps a limit
    only its own path has: a message limit its prompt reaches, or a token
    limit its generation of 7 tokens passes. The tool then runs a child agent
    that generates until a token limit of 15 stops it, on its third
    generation. With `run`, the child's `run()` applies that limit and owns
    it, so the tool returns and nothing more is kept. With `path`, the limit
    is entered around the tool call, which does not own it: it is kept
    beside the other limit, in entry order, and the call gets a tool error.
    """
    init_transcript(Transcript())
    calls = 0

    def outputs(*args: Any) -> ModelOutput:
        nonlocal calls
        calls += 1
        output = ModelOutput.from_content(model="mockllm/model", content="hi")
        output.usage = ModelUsage(input_tokens=3, output_tokens=4, total_tokens=7)
        return output

    model = get_model("mockllm/model", custom_outputs=outputs, memoize=False)
    running = anyio.Event()
    kept_limit = anyio.Event()

    @agent
    def child() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            while True:
                state.output = await model.generate("Say hi.")

        return execute

    async def run_child() -> str:
        """Run a child agent.

        Returns:
            How the child agent ended.
        """
        running.set()
        with anyio.fail_after(10):
            await kept_limit.wait()
        if stopped_by == "run":
            _, error = await run(child(), "Say hi.", limits=[token_limit(15)])
            assert error is not None and error.type == "token"
            return "stopped"
        await child()(AgentState(messages=[]))
        return "never"

    tool = ToolDef(
        run_child, name="run_child", description="Run a child agent.", parameters={}
    ).as_tool()
    bridge = _model_bridge(model, {"host": {"run_child": tool}}, require_proposal=False)
    generate = _forward_provider_errors(
        bridge_service.generate_completions(bridge), bridge
    )
    execute = bridge_service.call_tool(bridge)
    results: list[JsonValue] = []
    sources: list[Limit] = []

    async def call() -> None:
        if stopped_by == "run":
            results.append(await execute("host", "run_child", {}))
            return
        with token_limit(15) as path:
            sources.append(path)
            with pytest.raises(ToolError, match="token limit of 15"):
                await execute("host", "run_child", {})

    async def concurrent() -> None:
        with anyio.fail_after(10):
            await running.wait()
        if kept_by == "message":
            with message_limit(2) as own:
                reply = await generate(_ask_model_request(3, declare=False))
        else:
            with token_limit(5) as own:
                reply = await generate(_ask_model_request(1, declare=False))
        assert PROVIDER_ERROR_KEY in reply
        kept = bridge.generation_limit
        assert kept is not None and kept.source is own
        sources.append(own)
        kept_limit.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(call)
        tg.start_soon(concurrent)

    assert calls == (1 if kept_by == "token" else 0) + 3
    kept = bridge.generation_limit
    assert kept is not None
    assert [error.source for error in kept.limits] == sources
    if stopped_by == "run":
        assert results == ["stopped"]


@pytest.mark.parametrize("member_first", [False, True], ids=["sample", "member"])
async def test_forward_provider_errors_keeps_every_limit_reached(
    member_first: bool,
) -> None:
    """Every limit overlapping requests reach is kept, whichever arrives first.

    A sample message limit and a member token limit inside it give the same
    kept limits, in entry order, so the error raised at unwind reaches both
    owners. A request reaching the member limit after the sample limit was
    kept is answered with the kept error, which the sample limit leads.
    """
    with message_limit(10) as sample, token_limit(50) as member:
        sample_error = LimitExceededError("message", value=11, limit=10, source=sample)
        member_error = LimitExceededError("token", value=51, limit=50, source=member)
        errors = (
            [member_error, sample_error]
            if member_first
            else [
                sample_error,
                member_error,
            ]
        )
        bridge = _bridge()
        forward = _forward_provider_errors(_raising_together(errors), bridge)
        replies = await _forward_together(forward, 2)
    kept = bridge.generation_limit
    assert kept is not None
    assert kept.limits == [sample_error, member_error]
    assert kept.source is sample
    assert replies[-1] == {PROVIDER_ERROR_KEY: provider_error_payload(kept)}
    assert provider_error_payload(kept) != provider_error_payload(member_error)


async def test_forward_provider_errors_keeps_a_limit_reached_twice_once() -> None:
    """A limit node two overlapping requests reach is kept once."""
    with token_limit(10) as limit:
        errors = [
            LimitExceededError("token", value=11, limit=10, source=limit)
            for _ in range(2)
        ]
        first = errors[0]
        bridge = _bridge()
        forward = _forward_provider_errors(_raising_together(errors), bridge)
        await _forward_together(forward, 2)
    assert bridge.generation_limit is first
    assert first.limits == [first]


async def test_forward_provider_errors_keeps_the_limits_of_a_group() -> None:
    """Every limit in a failed generation's group is kept, behind a leading error too.

    The group's other errors are logged, and the scaffold gets the combined
    error's reply.
    """
    with message_limit(10) as sample, cost_limit(1.0) as scoped:
        message_error = LimitExceededError("message", value=11, limit=10, source=sample)
        cost_error = LimitExceededError("cost", value=1.5, limit=1.0, source=scoped)

        async def boom(
            json_data: dict[str, Any], headers: dict[str, str] | None = None
        ) -> dict[str, Any]:
            raise ExceptionGroup(
                "generations", [ValueError("judge bug"), cost_error, message_error]
            )

        bridge = _bridge()
        reply = await _forward_provider_errors(boom, bridge)({})
    kept = bridge.generation_limit
    assert kept is not None
    assert kept.limits == [message_error, cost_error]
    assert reply == {PROVIDER_ERROR_KEY: provider_error_payload(kept)}
    assert not bridge._failure_requested.is_set()


async def test_response_filter_group_of_limits_raises_their_combined_error() -> None:
    """A response filter's group of limits raises one error holding all of them.

    The group holds the scoped cost limit's error first, then the sample
    message limit's; the raised error lists both in entry order, and the
    bridge keeps both.
    """
    with message_limit(10) as sample, cost_limit(1.0) as scoped:
        message_error = LimitExceededError("message", value=11, limit=10, source=sample)
        cost_error = LimitExceededError("cost", value=1.5, limit=1.0, source=scoped)

        async def over_limits(
            model: Model, output: ModelOutput, generate_input: GenerateInput
        ) -> ModelOutput | None:
            raise ExceptionGroup("judges", [cost_error, message_error])

        model = get_model("mockllm/model")
        with pytest.raises(LimitExceededError) as excinfo:
            await bridge_util._apply_response_filter(
                over_limits,
                model,
                ModelOutput.from_content("mockllm/model", "hi"),
                GenerateInput([], [], "auto", GenerateConfig()),
            )
        raised = excinfo.value
        assert raised.limits == [message_error, cost_error]

        async def generate(
            json_data: dict[str, Any], headers: dict[str, str] | None = None
        ) -> dict[str, Any]:
            raise raised

        bridge = _bridge()
        await _forward_provider_errors(generate, bridge)({})
    kept = bridge.generation_limit
    assert kept is not None
    assert kept.limits == [message_error, cost_error]


@pytest.mark.parametrize("wrapper", ["bare", "grouped", "limit"])
async def test_forward_provider_errors_leaves_termination_to_the_dispatcher(
    wrapper: str,
) -> None:
    """A `TerminateSampleError` (e.g. from a request or response filter) is re-raised.

    The sandbox service dispatcher answers the RPC and propagates a termination
    out of the service task, which ends the sample, so the wrapper neither
    forwards it as a provider error nor signals the bridge's monitor task. This
    holds for a termination in a group or in the history of a limit too.
    """
    error = TerminateSampleError("Judge said stop.")

    async def boom(
        json_data: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        if wrapper == "grouped":
            raise ExceptionGroup("judge", [error])
        if wrapper == "limit":
            raise LimitExceededError("token", value=2, limit=1) from error
        raise error

    bridge = _bridge()
    with pytest.raises(
        (TerminateSampleError, ExceptionGroup, LimitExceededError)
    ) as excinfo:
        await _forward_provider_errors(boom, bridge)({})
    assert find_control_flow(excinfo.value) is error
    assert not bridge._failure_requested.is_set()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "mid_stream", [False, True], ids=["http-status", "sse-error-event"]
)
@pytest.mark.parametrize(
    ("error_type", "status"),
    [
        ("rate_limit_error", 429),
        ("overloaded_error", 529),
        ("timeout_error", 504),
    ],
)
async def test_bridge_forwards_retry_exhausted_anthropic_http_error(
    monkeypatch: pytest.MonkeyPatch, error_type: str, status: int, mid_stream: bool
) -> None:
    """Retry exhaustion preserves the provider's failure for the bridge client.

    With a finite retry budget the provider's error surfaces from `Model.generate()`
    as a tenacity `RetryError`; the bridge must still forward the status and message
    of the failure that exhausted it. Covered for an error carried on the HTTP
    status and for one delivered as a mid-stream SSE `error` event (status 200 until
    the provider normalizes it).
    """
    message = f"provider said {status}"
    raised_status = 200 if mid_stream else status
    model = get_model(
        "anthropic/claude-test",
        api_key="test-key",
        config=GenerateConfig(max_retries=1),
        memoize=False,
    )
    assert isinstance(model.api, AnthropicAPI)
    model.api.streaming = True
    attempts = 0

    async def fail_stream_request(*args: object, **kwargs: object) -> object:
        nonlocal attempts
        assert args[1] is True
        attempts += 1
        raise APIStatusError(
            "mid-stream error" if mid_stream else message,
            response=httpx2.Response(
                status_code=raised_status,
                request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
            ),
            body={
                "type": "error",
                "error": {"type": error_type, "message": message},
            },
        )

    monkeypatch.setattr(
        model.api, "_perform_request_and_continuations", fail_stream_request
    )

    async def generate_anthropic(
        json_data: dict[str, JsonValue],
        headers: dict[str, str] | None = None,
        *,
        metadata_headers: dict[str, str] | None = None,
    ) -> dict[str, JsonValue]:
        await model.generate(input="hello")
        raise AssertionError("model generation unexpectedly succeeded")

    result = await _forward_provider_errors(generate_anthropic, _bridge())({})

    assert attempts == 2
    assert result == {PROVIDER_ERROR_KEY: {"status": status, "message": message}}


# ---------- _model.py wrap path (end to end) ----------


class _ReturnsExceptionAPI(ModelAPI):
    """ModelAPI whose generate *returns* an exception (the wrapped `_model.py` path)."""

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        **model_args: Any,
    ) -> None:
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[],
            config=config,
        )
        self._status_code = model_args.get("status_code")
        self._message = model_args.get("message", "error")

    async def generate(self, *args: Any, **kwargs: Any) -> Any:
        return _ProviderError(self._message, self._status_code), None


async def test_model_generate_wraps_returned_exception_with_status() -> None:
    @modelapi(name="returnsexc")
    def returnsexc() -> type[ModelAPI]:
        return _ReturnsExceptionAPI

    try:
        model = get_model(
            "returnsexc/x", status_code=400, message="Could not process image"
        )
        with pytest.raises(ModelGenerateError) as excinfo:
            await model.generate(input="hello")
        assert excinfo.value.status_code == 400
        assert "Could not process image" in (excinfo.value.provider_message or "")
        # the original provider exception is chained as the cause
        assert excinfo.value.__cause__ is not None
    finally:
        del _registry["modelapi:returnsexc"]


# ---------- limits reached in a sandbox-bridged generation ----------


@dataclass
class _Request:
    """One chat completion request the scaffold makes, and how it is held.

    `messages` is the number of messages it carries, each with `content`.
    With `answered`, they are followed by the model's reply to them, as when a
    scaffold sends a conversation it has completed. With `after_first`, it
    waits for the scaffold's first request to be replied to before it
    generates; with `after_previous`, for the request before it. With `during_shutdown`, the agent returns once it starts and it
    generates once the bridge is killing the model proxy. A `held` reply write
    begins and then waits until it is cancelled.
    """

    messages: int = 1
    content: str = "Say hi."
    answered: bool = False
    after_first: bool = False
    after_previous: bool = False
    during_shutdown: bool = False
    held: bool = False

    def arm(self) -> None:
        """Make the events, in the event loop that waits on them."""
        self.generating = anyio.Event()
        self.writing = anyio.Event()
        self.replied = anyio.Event()


@dataclass
class _Scaffold:
    """The requests a bridged scaffold makes concurrently, and how it exits.

    Once every reply has been written, the scaffold exits: cleanly, with
    `fails` as a CLI wrapper does when the CLI exits unsuccessfully, or by
    raising what `unwinds_with` returns. A limit error escaping the bridge is
    added to `escaped`. The bridge applies `filter` and `response_filter` to its generations. With
    `slow_kill`, killing the model proxy lasts until an enclosing scope has
    cancelled the model service. With `cancel_on_kill`, killing it cancels the
    scope enclosing the bridge (`enclosing`), as an enclosing time limit
    expiring then would. With `overlap`, every request reaches the model
    before any generation returns, and each returns only once the reply to the
    one before it has been written. The bridge compacts with `compaction`.
    Each generation awaits `at_model`, with its input, once it reaches the
    model.
    """

    requests: list[_Request]
    fails: bool = False
    unwinds_with: Callable[[], Exception] | None = None
    filter: ModelGenerateFilter | None = None
    response_filter: ModelResponseFilter | None = None
    compaction: CompactionStrategy | None = None
    slow_kill: bool = False
    cancel_on_kill: bool = False
    overlap: bool = False
    at_model: Callable[[list[ChatMessage]], Awaitable[None]] | None = None
    escaped: list[LimitExceededError] = field(default_factory=list)
    enclosing: anyio.CancelScope = field(init=False)

    def arm(self) -> None:
        self.killing = anyio.Event()
        self.service_cancelled = anyio.Event()
        self.generations = 0
        self.in_flight = anyio.Event()
        self.written = [anyio.Event() for _ in self.requests]
        for request in self.requests:
            request.arm()

    async def generated(self, input: list[ChatMessage]) -> None:
        """Hold a generation at the model as `at_model` and `overlap` say."""
        if self.at_model is not None:
            await self.at_model(input)
        if not self.overlap:
            return
        arrival = self.generations
        self.generations += 1
        if self.generations == len(self.requests):
            self.in_flight.set()
        with anyio.fail_after(10):
            await self.in_flight.wait()
            if arrival > 0:
                await self.written[arrival - 1].wait()

    @property
    def during_shutdown(self) -> _Request | None:
        return next((r for r in self.requests if r.during_shutdown), None)


class _ExitedProxy:
    """A model proxy process that has already exited cleanly.

    Killing it lets a request held for the bridge's shutdown go on, and waits
    for its reply to be written or, for a judged reply, begun.
    """

    def __init__(self, scaffold: _Scaffold) -> None:
        self._scaffold = scaffold

    def __aiter__(self) -> _ExitedProxy:
        return self

    async def __anext__(self) -> object:
        raise StopAsyncIteration

    async def kill(self) -> None:
        if self._scaffold.cancel_on_kill:
            self._scaffold.enclosing.cancel()
        if self._scaffold.slow_kill:
            with anyio.fail_after(10):
                await self._scaffold.service_cancelled.wait()
            # let the bridge's other cancelled tasks finish too
            for _ in range(10):
                await anyio.lowlevel.checkpoint()
        request = self._scaffold.during_shutdown
        if request is not None:
            self._scaffold.killing.set()
            with anyio.fail_after(10):
                await (request.writing if request.held else request.replied).wait()


class _ProxySandbox:
    def __init__(self, scaffold: _Scaffold) -> None:
        self.exec_remote = AsyncMock(return_value=_ExitedProxy(scaffold))
        self._tools_user: str | None = None


Reply = tuple[JsonValue | None, str | None]


def _serve_generations(
    monkeypatch: pytest.MonkeyPatch, scaffold: _Scaffold, replies: list[Reply]
) -> None:
    """Make `sandbox_agent_bridge` serve the scaffold's requests, without a sandbox.

    The bridge, its model service methods and the sandbox service dispatcher
    are real; the sandbox, the model proxy process and the request transport
    (`dispatching_service`) are faked. The requests are handled concurrently,
    as the dispatcher handles them. Each reply the dispatcher writes, as
    (result, error), is appended to `replies` once the scaffold can read it;
    the write then waits a little longer, as request removal does, so a
    scaffold that exits on reading it can end the agent first.
    """
    monkeypatch.setattr(
        sandbox_bridge_module,
        "sandbox_with_injected_tools",
        AsyncMock(return_value=_ProxySandbox(scaffold)),
    )

    async def serve(
        *,
        methods: dict[str, Callable[..., Any]],
        started: anyio.Event,
        **kwargs: Any,
    ) -> None:
        scaffold.arm()
        generate = methods["generate_completions"]

        def service_for(request: _Request) -> SandboxService:
            async def held_generate(**params: Any) -> JsonValue:
                if request.after_first:
                    await scaffold.requests[0].replied.wait()
                if request.after_previous:
                    index = next(
                        i for i, r in enumerate(scaffold.requests) if r is request
                    )
                    await scaffold.requests[index - 1].replied.wait()
                if request.during_shutdown:
                    request.generating.set()
                    await scaffold.killing.wait()
                return cast(JsonValue, await generate(**params))

            service = dispatching_service(
                monkeypatch,
                "generate_completions",
                held_generate,
                {
                    "json_data": {
                        "model": "inspect",
                        "messages": [{"role": "user", "content": request.content}]
                        * request.messages
                        + (
                            [{"role": "assistant", "content": "hi"}]
                            if request.answered
                            else []
                        ),
                    }
                },
                [],
            )

            async def write_response(
                request_file: str,
                request_id: str,
                result: JsonValue | None,
                error: str | None = None,
            ) -> None:
                request.writing.set()
                if request.held:
                    await anyio.sleep_forever()
                replies.append((result, error))
                scaffold.written[len(replies) - 1].set()
                request.replied.set()
                await anyio.sleep(0.01)

            monkeypatch.setattr(service, "_write_response", write_response)
            return service

        services = [service_for(request) for request in scaffold.requests]
        started.set()
        async with anyio.create_task_group() as tg:
            for service in services:
                tg.start_soon(service._handle_request_tracked, REQUEST_FILE, REQUEST_ID)
        try:
            await anyio.sleep_forever()
        finally:
            scaffold.service_cancelled.set()

    monkeypatch.setattr(bridge_service, "sandbox_service", serve)


def _overlapping(first: _Request, held: _Request) -> ModelGenerateFilter:
    """A generate filter making `held` overlap `first`.

    `first` waits at the filter until `held` reaches it, and `held` then waits
    there until `first` is replied to. `held` has not been sent to the model,
    so it is refused when `first` records a limit. The two are told apart by
    their number of messages.
    """

    async def overlap(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> None:
        with anyio.fail_after(10):
            if len(input) == held.messages:
                held.generating.set()
                await first.replied.wait()
            else:
                await held.generating.wait()
        return None

    return overlap


class _Overlap(NamedTuple):
    filter: ModelGenerateFilter
    at_model: Callable[[list[ChatMessage]], Awaitable[None]]


def _overlapping_at_model(first: _Request, held: _Request) -> _Overlap:
    """A generate filter and `at_model` hold making `held` overlap `first` at the model.

    `first` waits at the filter until `held` reaches the model, and `held`
    stays at the model until `first` is replied to. `held` has been sent to
    the model, so it gets its output even when `first` records a limit. The
    two are told apart by their number of messages.
    """

    async def overlap(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> None:
        if len(input) != held.messages:
            with anyio.fail_after(10):
                await held.generating.wait()
        return None

    async def at_model(input: list[ChatMessage]) -> None:
        if len(input) == held.messages:
            held.generating.set()
            with anyio.fail_after(10):
                await first.replied.wait()

    return _Overlap(overlap, at_model)


@agent
def _bridged_agent(scaffold: _Scaffold) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        with anyio.CancelScope() as scaffold.enclosing:
            try:
                async with sandbox_agent_bridge(
                    state,
                    filter=scaffold.filter,
                    response_filter=scaffold.response_filter,
                    compaction=scaffold.compaction,
                ) as bridge:
                    request = scaffold.during_shutdown
                    if request is not None:
                        # complete while that generation is in flight
                        await request.generating.wait()
                    else:
                        # the scaffold, waiting on its model requests
                        with anyio.fail_after(10):
                            for request in scaffold.requests:
                                await request.replied.wait()
                        if scaffold.fails:
                            raise RuntimeError("The scaffold exited with an error.")
                        if scaffold.unwinds_with is not None:
                            raise scaffold.unwinds_with()
            except LimitExceededError as ex:
                scaffold.escaped.append(ex)
                raise
        return bridge.state

    return execute


class _Outcome(NamedTuple):
    sample: EvalSample
    errors: list[LimitExceededError | None]
    """The limit errors the `run()` of the bridged agent returned."""
    outer_errors: list[LimitExceededError | None]
    """The limit errors an enclosing `run()` returned."""
    replies: list[Reply]


def _run_bridged_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: Limit,
    scaffold: _Scaffold | None = None,
    sample_token_limit: int | None = None,
    outer_limit: Limit | None = None,
    max_connections: int | None = None,
    cache: bool = False,
) -> _Outcome:
    """Run a bridged agent under `run(limits=[limit])` in a one-sample eval.

    The agent's scaffold makes one request by default. With `outer_limit`,
    that `run()` is inside another `run()` applying it. The model makes at
    most `max_connections` generations at once, and looks its generations up
    in the cache with `cache`. The solver marks the
    sample's store once the outermost `run()` returns, so a sample that
    continued past the agent has `store["continued"]` set.
    """
    scaffold = scaffold or _Scaffold([_Request()])
    replies: list[Reply] = []
    _serve_generations(monkeypatch, scaffold, replies)
    output = ModelOutput.from_content(model="mockllm/model", content="hi")
    output.usage = ModelUsage(input_tokens=3, output_tokens=4, total_tokens=7)
    errors: list[LimitExceededError | None] = []
    outer_errors: list[LimitExceededError | None] = []

    async def outputs(input: list[ChatMessage], *args: Any) -> ModelOutput:
        await scaffold.generated(input)
        return output

    @agent
    def outer_agent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            state, error = await run(_bridged_agent(scaffold), state, limits=[limit])
            errors.append(error)
            return state

        return execute

    @solver
    def run_bridged() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if outer_limit is None:
                _, error = await run(
                    _bridged_agent(scaffold), state.messages, limits=[limit]
                )
                errors.append(error)
            else:
                _, error = await run(
                    outer_agent(), state.messages, limits=[outer_limit]
                )
                outer_errors.append(error)
            state.store.set("continued", True)
            return state

        return solve

    log = eval(
        Task(
            dataset=[Sample(input="Say hi.")],
            solver=run_bridged(),
            token_limit=sample_token_limit,
        ),
        model=get_model(
            "mockllm/model",
            config=GenerateConfig(
                max_connections=max_connections, cache=True if cache else None
            ),
            custom_outputs=outputs,
        ),
        log_dir=str(tmp_path),
        display="none",
    )[0]
    assert log.samples is not None
    return _Outcome(log.samples[0], errors, outer_errors, replies)


def _assert_error_replies(replies: list[Reply], count: int = 1) -> None:
    assert len(replies) == count
    for result, error in replies:
        assert error is None
        assert isinstance(result, dict) and PROVIDER_ERROR_KEY in result


def _assert_agent_limit(outcome: _Outcome, limit: Limit) -> LimitExceededError:
    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert sample.store.get("continued") is True
    [error] = outcome.errors
    assert error is not None and error.source is limit
    return error


def _assert_sample_token_limit(outcome: _Outcome, limit: int = 5) -> None:
    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is not None
    assert (sample.limit.type, sample.limit.limit) == ("token", limit)
    assert "continued" not in sample.store
    assert outcome.errors == []


@pytest.fixture
def _model_cost() -> Iterator[None]:
    set_model_info(
        "model",
        ModelInfo(
            cost=ModelCost(
                input=1000.0, output=1000.0, input_cache_write=0.0, input_cache_read=0.0
            )
        ),
    )
    yield
    clear_model_info_cache()


@pytest.mark.parametrize(
    ("make_limit", "limit_type"),
    [
        # one generation of 7 tokens
        pytest.param(lambda: token_limit(5), "token", id="token"),
        # $0.007 at $1000 per million tokens
        pytest.param(lambda: cost_limit(0.001), "cost", id="cost"),
        # the request carries one message: no room for the reply
        pytest.param(lambda: message_limit(1), "message", id="message"),
        pytest.param(lambda: turn_limit(0), "turn", id="turn"),
    ],
)
@pytest.mark.usefixtures("_model_cost")
def test_agent_limit_in_a_bridged_generation_ends_only_the_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_limit: Callable[[], Limit],
    limit_type: str,
) -> None:
    """A limit `run()` applied, reached in a bridged generation, ends only the agent.

    The scaffold gets an error reply and exits. As for a native agent, `run()`
    returns the limit error and the sample continues without a limit.
    """
    limit = make_limit()

    outcome = _run_bridged_agent(tmp_path, monkeypatch, limit)

    error = _assert_agent_limit(outcome, limit)
    assert error.type == limit_type
    _assert_error_replies(outcome.replies)


def test_sample_limit_in_a_bridged_generation_ends_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sample limit reached in a bridged generation ends the sample with that limit.

    The error propagates out of the agent, past the `run()` limits that do not
    own it, to the sample runner, which records it as for a native agent.
    """
    outcome = _run_bridged_agent(
        tmp_path, monkeypatch, token_limit(1000), sample_token_limit=5
    )

    _assert_sample_token_limit(outcome)
    _assert_error_replies(outcome.replies)


@pytest.mark.parametrize("owner", ["agent", "sample"])
def test_limit_in_a_bridged_generation_outlasts_a_failed_scaffold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    """A scaffold that exits with an error after reading a limit's reply leaves the limit.

    CLI wrappers raise when the CLI exits unsuccessfully, which it can do as
    soon as it has read the error reply. The limit is raised in place of that
    error, so the scope that applied it handles it.
    """
    limit = token_limit(5 if owner == "agent" else 1000)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold([_Request()], fails=True),
        sample_token_limit=5 if owner == "sample" else None,
    )

    if owner == "agent":
        _assert_agent_limit(outcome, limit)
    else:
        _assert_sample_token_limit(outcome)
    _assert_error_replies(outcome.replies)


@pytest.mark.parametrize("reply", ["written", "cancelled"])
@pytest.mark.parametrize("owner", ["agent", "sample"])
def test_limit_in_a_bridged_generation_during_shutdown_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, reply: str
) -> None:
    """A limit reached after the agent completed, while the bridge shuts down, is raised.

    It is not a cleanup error to log: the scope that applied it handles it, as
    when the agent is still running. A `run()` limit ends the agent; a sample
    limit ends the sample. This holds when the bridge's own cleanup cancels
    the reply too.
    """
    limit = token_limit(5 if owner == "agent" else 1000)
    request = _Request(during_shutdown=True, held=reply == "cancelled")

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold([request]),
        sample_token_limit=5 if owner == "sample" else None,
    )

    if owner == "agent":
        _assert_agent_limit(outcome, limit)
    else:
        _assert_sample_token_limit(outcome)
    if reply == "written":
        _assert_error_replies(outcome.replies)
    else:
        assert outcome.replies == []


def _sample_token_error() -> LimitExceededError:
    """An error for the sample's token limit of 1,000."""
    return LimitExceededError(
        "token", value=1001, limit=1000, source=sample_limits().token
    )


@pytest.mark.parametrize("grouped", [False, True], ids=["bare", "grouped"])
@pytest.mark.usefixtures("_model_cost")
def test_limit_the_agent_unwinds_with_joins_the_kept_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grouped: bool
) -> None:
    """A limit the bridged agent unwinds with is raised with the kept limits.

    The agent's request reaches its `run()` cost limit, which is kept. The
    agent then unwinds with the sample token limit's error, bare or in a
    group behind an ordinary error. The `run()` does not own the token limit,
    so the combined error passes it and the sample ends on the token limit.
    """
    unwound: list[LimitExceededError] = []

    def unwind() -> Exception:
        error = _sample_token_error()
        unwound.append(error)
        if grouped:
            return ExceptionGroup("agent", [RuntimeError("The CLI exited."), error])
        return error

    # $0.007 at $1000 per million tokens
    limit = cost_limit(0.001)
    scaffold = _Scaffold([_Request()], unwinds_with=unwind)
    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=scaffold,
        sample_token_limit=1000,
    )

    _assert_sample_token_limit(outcome, limit=1000)
    _assert_error_replies(outcome.replies)
    # the sample's token limit was entered first
    [escaped] = scaffold.escaped
    [token_error] = unwound
    [first, kept] = escaped.limits
    assert first is token_error
    assert kept.type == "cost" and kept.source is limit


@pytest.mark.parametrize("leading", ["limit", "error"])
@pytest.mark.usefixtures("_model_cost")
def test_group_the_agent_unwinds_with_keeps_every_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leading: str
) -> None:
    """With no limit kept, a group led by a limit raises the combined error of its limits.

    The agent unwinds with a group of its `run()` cost limit's error and the
    sample token limit's error. The `run()` does not own the token limit, so
    the sample ends on it. A group led by an ordinary error still fails the
    sample with that error.
    """
    limit = cost_limit(1.0)
    unwound: list[LimitExceededError] = []

    def unwind() -> Exception:
        unwound.extend(
            [
                LimitExceededError("cost", value=1.5, limit=1.0, source=limit),
                _sample_token_error(),
            ]
        )
        members: list[Exception] = list(unwound)
        if leading == "error":
            members.insert(0, RuntimeError("The scaffold exited with an error."))
        return ExceptionGroup("agent", members)

    scaffold = _Scaffold([_Request()], unwinds_with=unwind)
    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=scaffold,
        sample_token_limit=1000,
    )

    if leading == "limit":
        _assert_sample_token_limit(outcome, limit=1000)
        # the sample's token limit was entered first
        [escaped] = scaffold.escaped
        cost_error, token_error = unwound
        assert escaped.limits == [token_error, cost_error]
    else:
        assert scaffold.escaped == []
        sample = outcome.sample
        assert sample.error is not None
        assert "The scaffold exited with an error." in sample.error.message
        assert sample.limit is None
        assert outcome.errors == []


@pytest.mark.parametrize("first", ["sample", "agent"])
def test_concurrent_bridged_generations_raise_the_sample_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Of limits reached by concurrent bridged generations, the sample's is raised.

    One request reaches the sample's token limit, another the `run()` message
    limit, in either order, with the requests overlapping. When the `run()`
    limit is first, the sample's request is at the model when it is kept.
    Both are kept, and the `run()` does not own the sample's limit, so the
    sample ends with it rather than continuing past it.
    """
    # 7 tokens: over the sample's token limit
    sample_request = _Request()
    # 2 messages: no room for a reply under the run() limit
    agent_request = _Request(messages=2)
    requests = [sample_request, agent_request]
    if first == "sample":
        scaffold = _Scaffold(
            requests, filter=_overlapping(sample_request, held=agent_request)
        )
    else:
        overlap = _overlapping_at_model(agent_request, held=sample_request)
        scaffold = _Scaffold(requests, filter=overlap.filter, at_model=overlap.at_model)
    limit = message_limit(2)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=scaffold,
        sample_token_limit=5,
    )

    _assert_sample_token_limit(outcome)
    _assert_error_replies(outcome.replies, count=2)


@pytest.mark.parametrize("enclosing", ["sample", "run", "sample-other-type"])
@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_overlapping_bridged_generations_raise_the_enclosing_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    enclosing: str,
    backend: str,
) -> None:
    """A limit enclosing the first reached by overlapping generations is raised.

    Two requests are in flight together. The first reply reaches the bridged
    agent's `run()` token limit (or, for `sample-other-type`, its cost limit),
    the second a token limit enclosing it: the sample's, or an enclosing
    `run()`'s. The enclosing limit is raised, so its scope handles it, and the
    inner `run()` does not catch it.
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    # 7 tokens per generation: the first is over the inner limit only
    inner: Limit = token_limit(5)
    inner_value: float = 5
    if enclosing == "sample-other-type":
        # $0.007 per generation at $1000 per million tokens
        request.getfixturevalue("_model_cost")
        inner, inner_value = cost_limit(0.005), 0.005
    outer = token_limit(10) if enclosing == "run" else None

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        inner,
        scaffold=_Scaffold([_Request(), _Request()], overlap=True),
        sample_token_limit=None if outer is not None else 10,
        outer_limit=outer,
    )

    reached = [
        event.limit
        for event in outcome.sample.events
        if isinstance(event, SampleLimitEvent)
    ]
    # the second generation's check raises both limits, each with its event
    assert reached == [inner_value, 10, inner_value]
    if outer is None:
        _assert_sample_token_limit(outcome, limit=10)
    else:
        sample = outcome.sample
        assert sample.error is None, sample.error
        assert sample.limit is None
        assert sample.store.get("continued") is True
        assert outcome.errors == []
        [error] = outcome.outer_errors
        assert error is not None and error.source is outer
    _assert_error_replies(outcome.replies, count=2)


@pytest.mark.parametrize("owner", ["agent", "sample"])
def test_limit_in_a_bridged_filter_task_group_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    """A limit a generate filter's task group reaches is raised, though grouped.

    The filter generates in a task group, which raises the generation's token
    limit in an exception group. The scope that applied the limit handles it.
    """
    limit = token_limit(5 if owner == "agent" else 1000)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold([_Request()], filter=_generates_in_a_task_group),
        sample_token_limit=5 if owner == "sample" else None,
    )

    if owner == "agent":
        _assert_agent_limit(outcome, limit)
    else:
        _assert_sample_token_limit(outcome)
    _assert_error_replies(outcome.replies)


def test_refusal_before_a_limit_in_a_response_filter_group_fails_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal first in a response filter's group fails the sample, as natively.

    The filter's judge generation reaches the `run()` token limit, and the
    filter raises a refusal and that limit together. The bridge reduces the
    group to the refusal, which fails the sample; the limit behind it is not
    raised.
    """

    async def refuses_over_a_limit(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput | None:
        try:
            await model.generate("Judge this.")
        except LimitExceededError as ex:
            raise ExceptionGroup("judges", [_refusal(), ex])
        raise AssertionError("The judge's generation is within the limit.")

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        # 7 tokens each for the agent's generation and the judge's
        token_limit(10),
        # the reply never completes: only the failure ends the agent
        scaffold=_Scaffold([_Request(held=True)], response_filter=refuses_over_a_limit),
    )

    sample = outcome.sample
    assert sample.error is not None
    assert "refus" in sample.error.message.lower(), sample.error.message
    assert sample.limit is None
    assert "continued" not in sample.store
    assert outcome.errors == []


def test_handled_limit_behind_a_provider_error_is_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit a generate filter handled is not raised for the provider error after it.

    The filter generates under its own token limit, catches the limit error
    after that limit's scope has exited, and its fallback fails with a
    provider error. The scaffold gets that error's 500 reply; the agent and
    the sample are not limited.
    """

    async def falls_back(
        model: Model,
        messages: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        try:
            with token_limit(5):
                return await model.generate(messages, tools, tool_choice, config)
        except LimitExceededError:
            raise APIStatusError(
                "The fallback failed.",
                response=httpx2.Response(
                    status_code=500,
                    request=httpx2.Request("POST", "https://api.example.com"),
                ),
                body=None,
            )

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        token_limit(1000),
        scaffold=_Scaffold([_Request()], filter=falls_back),
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert sample.store.get("continued") is True
    assert outcome.errors == [None]
    _assert_error_replies(outcome.replies)
    [(result, _)] = outcome.replies
    assert isinstance(result, dict)
    payload = result[PROVIDER_ERROR_KEY]
    assert isinstance(payload, dict) and payload["status"] == 500


def test_limits_in_a_bridged_filter_group_are_raised_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limits in a generate filter's group are kept and raised as one error.

    The group holds the bridged agent's `run()` message limit, then the
    enclosing `run()`'s token limit. The agent's `run()` does not own the
    token limit, so the error passes it; the enclosing `run()`, inside which
    both were entered, returns it, with the token limit's fields first.
    """
    inner = message_limit(10)
    outer = token_limit(1000)

    async def over_limits(
        model: Model,
        messages: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        raise ExceptionGroup(
            "generations",
            [
                LimitExceededError("message", value=11, limit=10, source=inner),
                LimitExceededError("token", value=1001, limit=1000, source=outer),
            ],
        )

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        inner,
        scaffold=_Scaffold([_Request()], filter=over_limits),
        outer_limit=outer,
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert sample.store.get("continued") is True
    assert outcome.errors == []
    [error] = outcome.outer_errors
    assert error is not None and error.source is outer
    assert [limit.source for limit in error.limits] == [outer, inner]
    _assert_error_replies(outcome.replies)


@pytest.mark.parametrize(
    ("first", "held"),
    [
        ("refusal", True),
        ("refusal", False),
        ("limit", False),
        ("nested_refusal", True),
    ],
    ids=["refusal", "refusal_completed", "limit", "nested_refusal"],
)
def test_first_of_a_bridged_filter_group_of_limits_and_refusals_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, held: bool
) -> None:
    """A generate filter's group of only limits and refusals counts as its first member.

    As for a response filter's group: a refusal first, also in a nested group,
    fails the sample; a limit first is raised and the agent's `run()` handles
    it. A refusal's reply is held, so only the failure ends the agent, or
    completed, so the scaffold reads it and returns.
    """
    limit = message_limit(10)

    async def over_limit_and_refused(
        model: Model,
        messages: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        error = LimitExceededError("message", value=11, limit=10, source=limit)
        members: list[Exception] = {
            "refusal": [_refusal(), error],
            "limit": [error, _refusal()],
            "nested_refusal": [ExceptionGroup("judges", [_refusal()]), error],
        }[first]
        raise ExceptionGroup("generations", members)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold([_Request(held=held)], filter=over_limit_and_refused),
    )

    if first == "limit":
        _assert_agent_limit(outcome, limit)
        _assert_error_replies(outcome.replies)
    else:
        sample = outcome.sample
        assert sample.error is not None
        assert "refus" in sample.error.message.lower(), sample.error.message
        assert sample.limit is None
        assert "continued" not in sample.store
        assert outcome.errors == []


def test_request_after_a_bridged_turn_limit_does_not_generate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request after a turn limit was reached gets its error reply without a generation."""
    limit = turn_limit(0)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold([_Request(), _Request(after_first=True)]),
    )

    _assert_agent_limit(outcome, limit)
    _assert_error_replies(outcome.replies, count=2)
    assert "mockllm/model" not in outcome.sample.model_usage


async def _generates_in_a_task_group(
    model: Model,
    messages: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
) -> ModelOutput:
    outputs: list[ModelOutput] = []

    async def generate() -> None:
        outputs.append(await model.generate(messages, tools, tool_choice, config))

    async with anyio.create_task_group() as tg:
        tg.start_soon(generate)
    return outputs[0]


async def _generates_in_a_nested_task_group(
    model: Model,
    messages: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
) -> ModelOutput:
    outputs: list[ModelOutput] = []

    async def generate() -> None:
        outputs.append(
            await _generates_in_a_task_group(
                model, messages, tools, tool_choice, config
            )
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(generate)
    return outputs[0]


@pytest.mark.parametrize(
    "filter",
    [
        pytest.param(None, id="generation"),
        pytest.param(_generates_in_a_task_group, id="filter_group"),
        pytest.param(_generates_in_a_nested_task_group, id="filter_nested_group"),
    ],
)
def test_unpriced_bridged_model_under_a_cost_limit_fails_the_sample(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filter: ModelGenerateFilter | None,
) -> None:
    """A bridged generation of a model with no cost data, under a cost limit, fails the sample.

    It is refused before dispatch, from the bridge's own generation or from
    a request filter's task group. The scaffold gets an error reply and
    returns normally; the sample still fails, through `request_fail()`.
    """
    dispatched: list[list[ChatMessage]] = []

    async def at_model(input: list[ChatMessage]) -> None:
        dispatched.append(input)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        cost_limit(1.0),
        scaffold=_Scaffold([_Request()], filter=filter, at_model=at_model),
    )

    sample = outcome.sample
    assert sample.error is not None
    assert "No cost data for 'mockllm/model'" in sample.error.message
    assert UnmeteredCallError.__name__ in sample.error.traceback
    assert sample.limit is None
    assert "continued" not in sample.store
    assert dispatched == []
    _assert_error_replies(outcome.replies)


def test_unpriced_bridged_request_served_from_the_cache_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpriced bridged request served from the cache under a cost limit makes no price check."""
    cached = ModelOutput.from_content(model="mockllm/model", content="cached")
    monkeypatch.setattr(model_module, "cache_fetch", lambda entry: cached)
    dispatched: list[list[ChatMessage]] = []

    async def at_model(input: list[ChatMessage]) -> None:
        dispatched.append(input)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        cost_limit(1.0),
        scaffold=_Scaffold([_Request()], at_model=at_model),
        cache=True,
    )

    assert outcome.sample.error is None, outcome.sample.error
    assert outcome.errors == [None]
    assert dispatched == []
    [(result, error)] = outcome.replies
    assert error is None
    assert isinstance(result, dict) and PROVIDER_ERROR_KEY not in result


def test_unpriced_request_after_a_kept_message_limit_gets_the_kept_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request after the bridge kept a limit gets that limit's reply, not a price refusal."""
    limit = message_limit(1)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        # the request carries one message: no room for the reply
        limit,
        scaffold=_Scaffold([_Request(), _Request(after_previous=True)]),
        outer_limit=cost_limit(1.0),
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    [error] = outcome.errors
    assert error is not None and error.source is limit
    assert outcome.outer_errors == [None]
    _assert_error_replies(outcome.replies, count=2)
    for result, _ in outcome.replies:
        assert isinstance(result, dict)
        assert "cost data" not in str(result[PROVIDER_ERROR_KEY])


async def _compact_natively(
    self: ModelAPI,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    config: GenerateConfig,
    instructions: str | None = None,
) -> tuple[list[ChatMessage], ModelUsage]:
    """Native compaction for the mock model: one short message, for 7 tokens."""
    usage = ModelUsage(input_tokens=3, output_tokens=4, total_tokens=7)
    return [ChatMessageUser(content="compacted")], usage


def _model_event_origins(events: Sequence[Event]) -> tuple[int, int]:
    """The number of generation and of compaction `ModelEvent`s."""
    model_events = [event for event in events if isinstance(event, ModelEvent)]
    compactions = sum(event.origin == "compaction" for event in model_events)
    return len(model_events) - compactions, compactions


def _retry() -> _Request:
    return _Request(after_previous=True)


def _resend() -> _Request:
    return _Request(answered=True, after_previous=True)


@pytest.mark.parametrize(
    ("make_limit", "requests", "succeeded", "compactions", "generations"),
    [
        # the first compaction's 7 tokens cross it
        pytest.param(
            lambda: token_limit(5),
            [_Request(), _retry(), _retry()],
            0,
            1,
            0,
            id="token",
        ),
        # the first compaction's $0.007 at $1000 per million tokens crosses it
        pytest.param(
            lambda: cost_limit(0.001),
            [_Request(), _retry(), _retry()],
            0,
            1,
            0,
            id="cost",
        ),
        # the first request and its reply fill it; resending them with
        # another reply would exceed it
        pytest.param(
            lambda: message_limit(2),
            [_Request(), _resend(), _resend()],
            1,
            2,
            2,
            id="message",
        ),
    ],
)
@pytest.mark.parametrize("backend", ["asyncio", "trio"])
@pytest.mark.usefixtures("_model_cost")
def test_retries_after_a_bridged_limit_make_no_model_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    make_limit: Callable[[], Limit],
    requests: list[_Request],
    succeeded: int,
    compactions: int,
    generations: int,
) -> None:
    """A request after a bridged limit is recorded gets its error reply without a model call.

    The bridge compacts natively. A token or cost limit is crossed by the
    first request's compaction. The message limit is reached by the second
    request: compaction shortens it enough to generate, but tracking the
    reply exceeds the limit. Each later request, one at a time, makes no
    model call (no compaction, no generation) and gets the limit's error
    reply.
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    calls = 0

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage]:
        nonlocal calls
        calls += 1
        return await _compact_natively(*args)

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    limit = make_limit()

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold(
            [replace(request) for request in requests],
            # with the (empty) tools, a request is 4 tokens and its compacted input 3
            compaction=CompactionNative(threshold=3),
        ),
    )

    _assert_agent_limit(outcome, limit)
    replies = outcome.replies
    for result, error in replies[:succeeded]:
        assert error is None
        assert isinstance(result, dict) and PROVIDER_ERROR_KEY not in result
    _assert_error_replies(replies[succeeded:], count=len(requests) - succeeded)
    assert calls == compactions
    assert _model_event_origins(outcome.sample.events) == (generations, compactions)


@pytest.mark.parametrize(
    "make_limit",
    [
        # a compaction and a generation of 7 tokens each
        pytest.param(lambda: token_limit(14), id="token"),
        # $0.007 each at $1000 per million tokens
        pytest.param(lambda: cost_limit(0.014), id="cost"),
    ],
)
@pytest.mark.parametrize("backend", ["asyncio", "trio"])
@pytest.mark.usefixtures("_model_cost")
def test_request_after_a_reached_budget_makes_no_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    make_limit: Callable[[], Limit],
) -> None:
    """A request once a token or cost limit is reached is refused before compaction and the filter.

    The first request's compaction and generation use the whole budget
    without exceeding it, so no limit is recorded. The next request, which
    would be compacted, is refused with the limit without reaching the
    filter or making a model call.
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    calls = 0
    filtered = 0

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage]:
        nonlocal calls
        calls += 1
        return await _compact_natively(*args)

    async def count(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> None:
        nonlocal filtered
        filtered += 1
        return None

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    limit = make_limit()

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold(
            [_Request(), _resend()],
            filter=count,
            # with the (empty) tools, a request is 4 tokens and its compacted input 3
            compaction=CompactionNative(threshold=3),
        ),
    )

    _assert_agent_limit(outcome, limit)
    result, error = outcome.replies[0]
    assert error is None
    assert isinstance(result, dict) and PROVIDER_ERROR_KEY not in result
    _assert_error_replies(outcome.replies[1:])
    assert (calls, filtered) == (1, 1)
    assert _model_event_origins(outcome.sample.events) == (1, 1)


@pytest.mark.parametrize(
    "make_limit",
    [
        # the first compaction's 7 tokens cross it
        pytest.param(lambda: token_limit(5), id="token"),
        # the first compaction's $0.007 at $1000 per million tokens crosses it
        pytest.param(lambda: cost_limit(0.001), id="cost"),
    ],
)
@pytest.mark.parametrize("backend", ["asyncio", "trio"])
@pytest.mark.usefixtures("_model_cost")
def test_compactions_queued_behind_a_bridged_limit_make_no_model_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    make_limit: Callable[[], Limit],
) -> None:
    """Concurrent requests waiting to compact when a compaction crosses a limit make no model call.

    Three requests pass the bridge's limit check before any compaction ends,
    then wait for the compaction lock. The first compaction crosses the token
    or cost limit. The compactions still waiting are refused before they reach
    the provider, and every request gets the limit's error reply.
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    requests = [_Request(content=f"Say hi {i}.") for i in range(3)]
    checked = 0
    all_checked: list[anyio.Event] = []

    def count_checks() -> None:
        nonlocal checked
        _check_limits_before_dispatch()
        if not all_checked:
            all_checked.append(anyio.Event())
        checked += 1
        if checked == len(requests):
            all_checked[0].set()

    calls = 0

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage]:
        nonlocal calls
        calls += 1
        # every request has passed the bridge's check before this one ends
        with anyio.fail_after(10):
            await all_checked[0].wait()
        return await _compact_natively(*args)

    monkeypatch.setattr(bridge_util, "_check_limits_before_dispatch", count_checks)
    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    limit = make_limit()

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold(
            requests,
            # with the (empty) tools, a request is 4 tokens and its compacted input 3
            compaction=CompactionNative(threshold=3),
        ),
    )

    _assert_agent_limit(outcome, limit)
    _assert_error_replies(outcome.replies, count=len(requests))
    assert (checked, calls) == (len(requests), 1)
    assert _model_event_origins(outcome.sample.events) == (0, 1)


@pytest.mark.parametrize(
    ("make_limit", "wait", "errors", "provider_calls"),
    [
        # the first generation is the one turn: the others are refused
        pytest.param(lambda: turn_limit(1), "connection", 2, 1, id="turn-connection"),
        # each request is compacted to one message: no room for the reply
        pytest.param(
            lambda: message_limit(1), "compaction", 3, 3, id="message-compaction"
        ),
    ],
)
@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_requests_waiting_when_a_bridged_limit_is_kept_stop_on_their_own_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    make_limit: Callable[[], Limit],
    wait: str,
    errors: int,
    provider_calls: int,
) -> None:
    """Requests waiting to call the model when a bridged limit is kept stop on node state.

    Three requests pass the bridge's checks before any model call ends, then
    wait: for the model's one connection, or for the compaction lock (the
    bridge compacts natively). The first request reaches a turn or message
    limit. A reached turn limit refuses the others' generations once their
    wait ends. A message limit is not checked before a provider call, so each
    admitted request makes its compaction and reaches the limit itself.
    Every refused request gets the limit's error reply, and so does a request
    that exceeded the limit (the message limit).
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    requests = [_Request(content=f"Say hi {i}.") for i in range(3)]
    checked = 0
    all_checked: list[anyio.Event] = []

    def count_checks() -> None:
        nonlocal checked
        _check_limits_before_dispatch()
        if not all_checked:
            all_checked.append(anyio.Event())
        checked += 1
        if checked == len(requests):
            all_checked[0].set()

    calls = 0

    async def provider_call(*args: Any) -> None:
        nonlocal calls
        calls += 1
        # every request has passed the bridge's checks before this call ends
        with anyio.fail_after(10):
            await all_checked[0].wait()

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage]:
        await provider_call()
        return await _compact_natively(*args)

    monkeypatch.setattr(bridge_util, "_check_limits_before_dispatch", count_checks)
    compaction: CompactionStrategy | None = None
    if wait == "compaction":
        monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
        # with the (empty) tools, a request is 4 tokens and its compacted input 3
        compaction = CompactionNative(threshold=3)
    limit = make_limit()

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold(requests, compaction=compaction, at_model=provider_call),
        max_connections=1 if wait == "connection" else None,
    )

    _assert_agent_limit(outcome, limit)
    assert len(outcome.replies) == len(requests)
    _assert_error_replies(
        [
            reply
            for reply in outcome.replies
            if isinstance(reply[0], dict) and PROVIDER_ERROR_KEY in reply[0]
        ],
        count=errors,
    )
    assert (checked, calls) == (len(requests), provider_calls)


@pytest.mark.parametrize("shortened_by", ["compaction", "filter"])
@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_side_request_over_the_message_limit_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, shortened_by: str
) -> None:
    """A side request longer than the message limit succeeds while the agent's conversation is under it.

    The scaffold's conversation has two messages after its first request. A
    later unrelated request (such as a title request) carries five messages,
    at the `run()` message limit, but compaction or a filter that returns the
    output means the model is never given five messages. Bridge state tracking
    does not adopt it, so the agent is under its limit and the request gets
    its reply, as without the early limit check.
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    compaction: CompactionStrategy | None = None
    filter: ModelGenerateFilter | None = None
    if shortened_by == "compaction":

        async def compact(
            self: ModelAPI,
            input: list[ChatMessage],
            tools: list[ToolInfo],
            config: GenerateConfig,
            instructions: str | None = None,
        ) -> tuple[list[ChatMessage], ModelUsage]:
            return [ChatMessageUser(content="compacted")], ModelUsage()

        monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
        compaction = CompactionNative(threshold=3)
    else:

        async def filter(
            model: Model,
            messages: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice | None,
            config: GenerateConfig,
        ) -> ModelOutput:
            return ModelOutput.from_content(model="mockllm/model", content="hi")

    limit = message_limit(5)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold(
            [
                _Request(),
                _Request(messages=5, content="Name this session.", after_first=True),
            ],
            compaction=compaction,
            filter=filter,
        ),
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert outcome.errors == [None]
    assert len(outcome.replies) == 2
    for result, error in outcome.replies:
        assert error is None
        assert isinstance(result, dict) and PROVIDER_ERROR_KEY not in result


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_side_request_overlapping_the_first_generation_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """A side request longer than the message limit succeeds while the first request is in flight.

    The agent's first request is held in the filter until a five-message side
    request reaches it, at the `run()` message limit; the side request's
    filter answers it once the first request has been replied to. Neither is
    given to the model, and bridge state tracking adopts only the first, so
    the agent ends under its limit and both get their replies.
    """
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    first = _Request()
    side = _Request(messages=5, content="Name this session.")

    async def filter(
        model: Model,
        messages: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        with anyio.fail_after(10):
            if messages[0].text == side.content:
                side.generating.set()
                await first.replied.wait()
            else:
                await side.generating.wait()
        return ModelOutput.from_content(model="mockllm/model", content="hi")

    limit = message_limit(5)

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        limit,
        scaffold=_Scaffold([first, side], filter=filter),
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert outcome.errors == [None]
    assert len(outcome.replies) == 2
    for result, error in outcome.replies:
        assert error is None
        assert isinstance(result, dict) and PROVIDER_ERROR_KEY not in result


def test_failure_after_a_bridged_limit_fails_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure an overlapping generation requests ends the sample, not the recorded limit.

    The first request reaches the `run()` message limit while the second is
    at the model. The second's response filter fails, which fails the sample.
    """

    async def fails(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput | None:
        raise ValueError("The response filter failed.")

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        message_limit(2),
        scaffold=_Scaffold(
            [first := _Request(messages=2), second := _Request()],
            filter=(overlap := _overlapping_at_model(first, held=second)).filter,
            at_model=overlap.at_model,
            response_filter=fails,
        ),
    )

    sample = outcome.sample
    assert sample.error is not None
    assert "The response filter failed." in sample.error.message
    assert sample.limit is None
    assert "continued" not in sample.store
    assert outcome.errors == []


@pytest.mark.parametrize("recorded", [True, False], ids=("recorded", "no_record"))
def test_failure_before_a_cancellation_during_bridge_shutdown_fails_the_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    """A requested failure unwinding the agent is not lost to a later cancellation.

    A response filter fails, which unwinds the agent. While the bridge kills
    the model proxy, a scope enclosing it is cancelled. The failure ends the
    sample whether or not an earlier request recorded a limit.
    """

    async def fails(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput | None:
        raise ValueError("The response filter failed.")

    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        # the first request carries 2 messages: no room for a reply under 2
        message_limit(2 if recorded else 10),
        scaffold=_Scaffold(
            # the second reply never completes: only the failure ends the agent
            [first := _Request(messages=2), second := _Request(held=True)],
            filter=(overlap := _overlapping_at_model(first, held=second)).filter,
            at_model=overlap.at_model,
            response_filter=fails,
            cancel_on_kill=True,
        ),
    )

    sample = outcome.sample
    assert sample.error is not None
    assert "The response filter failed." in sample.error.message
    assert sample.limit is None
    assert "continued" not in sample.store
    assert outcome.errors == []


def test_enclosing_time_limit_during_a_bridged_limit_reply_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An enclosing time limit that cancels the agent after a limit's reply wins.

    The generation reaches the inner `run()` token limit, but the enclosing
    `run()` time limit expires while the reply is being written. The
    cancellation passes through unchanged, so the enclosing `run()` returns its
    time limit error; the recorded limit is not raised in its place.
    """
    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        token_limit(5),
        scaffold=_Scaffold([_Request(held=True)]),
        outer_limit=time_limit(0.5),
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert sample.store.get("continued") is True
    assert outcome.errors == []
    [error] = outcome.outer_errors
    assert error is not None and error.type == "time"
    assert outcome.replies == []


def test_enclosing_time_limit_during_bridge_shutdown_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An enclosing time limit that expires while the bridge kills the proxy wins.

    The generation reaches the inner `run()` token limit and the agent returns
    after its reply. The enclosing `run()` time limit expires while the bridge
    is killing the model proxy, inside a shielded scope. The cancellation is
    delivered rather than replaced by the recorded limit, so the enclosing
    `run()` returns its time limit error.
    """
    outcome = _run_bridged_agent(
        tmp_path,
        monkeypatch,
        token_limit(5),
        scaffold=_Scaffold([_Request()], slow_kill=True),
        outer_limit=time_limit(0.5),
    )

    sample = outcome.sample
    assert sample.error is None, sample.error
    assert sample.limit is None
    assert sample.store.get("continued") is True
    assert outcome.errors == []
    [error] = outcome.outer_errors
    assert error is not None and error.type == "time"
    _assert_error_replies(outcome.replies)


# ---------- Rejected oversized prompts (context length overflow) ----------


def test_provider_error_payload_preserves_context_length_code() -> None:
    ex = BridgeContextLengthError("prompt is too long: 528239 tokens > 200000 maximum")
    payload = provider_error_payload(ex)
    assert payload == {
        "status": 400,
        "message": "prompt is too long: 528239 tokens > 200000 maximum",
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("dialect", "json_data"),
    [
        (
            "anthropic",
            {
                "model": "inspect",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "hi"}],
            },
        ),
        (
            "completions",
            {
                "model": "inspect",
                "messages": [{"role": "user", "content": "hi"}],
            },
        ),
        (
            "responses",
            {
                "model": "inspect",
                "input": "hi",
            },
        ),
        (
            "google",
            {
                "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            },
        ),
    ],
)
async def test_bridge_forwards_rejected_model_length_as_context_overflow_error(
    dialect: str, json_data: dict[str, JsonValue]
) -> None:
    """A provider-rejected prompt (model_length + error) becomes a 400 overflow error."""
    from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request
    from inspect_ai.agent._bridge.completions import inspect_completions_api_request
    from inspect_ai.agent._bridge.google_api import inspect_google_api_request
    from inspect_ai.agent._bridge.responses import inspect_responses_api_request
    from inspect_ai.model._providers._litellm_proxy_errors import (
        litellm_error_model_output,
    )

    overflow_msg = "prompt is too long: 528239 tokens > 200000 maximum"
    overflow_output = litellm_error_model_output(
        "mockllm/model",
        f"litellm.ContextWindowExceededError: AnthropicError - {overflow_msg}"
        "\nmodel=primary. context_window_fallbacks=['backup']."
        "\n\nLiteLLM: model group 'primary' failed. litellm.ContentPolicyViolationError: blocked",
    )
    assert overflow_output is not None
    assert overflow_output.error == overflow_msg
    model = get_model("mockllm/model", custom_outputs=[overflow_output])
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
    )

    async def call_dialect(
        json_data: dict[str, JsonValue], headers: dict[str, str] | None = None
    ) -> dict[str, JsonValue]:
        if dialect == "anthropic":
            res_a = await inspect_anthropic_api_request(
                json_data, headers, {}, {}, bridge
            )
            return cast(dict[str, JsonValue], res_a.model_dump(mode="json"))
        if dialect == "completions":
            res_c = await inspect_completions_api_request(json_data, headers, bridge)
            return cast(dict[str, JsonValue], res_c.model_dump(mode="json"))
        if dialect == "responses":
            res_r = await inspect_responses_api_request(
                json_data, headers, {}, {}, bridge
            )
            return cast(dict[str, JsonValue], res_r.model_dump(mode="json"))
        res_g = await inspect_google_api_request(
            json_data, {}, {}, bridge, requested_model="inspect"
        )
        return cast(dict[str, JsonValue], res_g)

    wrapped = _forward_provider_errors(call_dialect, bridge)
    result = await wrapped(json_data, None)

    assert PROVIDER_ERROR_KEY in result
    assert result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": overflow_msg,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
async def test_bridge_preserves_in_band_model_length_without_error() -> None:
    """In-band context-window truncation (error=None, e.g. Bedrock/Grok) stays a normal reply."""
    from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request

    truncated_output = ModelOutput.from_content(
        model="mockllm/model",
        content="Partial generated answer before hitting window",
        stop_reason="model_length",
    )
    assert truncated_output.error is None
    model = get_model("mockllm/model", custom_outputs=[truncated_output])
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
    )

    async def call_anthropic(
        json_data: dict[str, JsonValue], headers: dict[str, str] | None = None
    ) -> dict[str, JsonValue]:
        res = await inspect_anthropic_api_request(json_data, headers, {}, {}, bridge)
        return cast(dict[str, JsonValue], res.model_dump(mode="json"))

    wrapped = _forward_provider_errors(call_anthropic, bridge)
    result = await wrapped(
        {
            "model": "inspect",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": "hi"}],
        },
        None,
    )

    assert PROVIDER_ERROR_KEY not in result
    assert result["stop_reason"] == "max_tokens"


def test_rejected_model_length_providers_set_error_field() -> None:
    """Rejected-request model_length conversions set `error` across providers."""
    from inspect_ai.model._openai import openai_refusal_model_output
    from inspect_ai.model._providers._litellm_proxy_errors import (
        litellm_error_model_output,
    )

    openai_out = openai_refusal_model_output(
        "gpt-4o",
        code="context_length_exceeded",
        error_type="invalid_request_error",
        message="This model's maximum context length is 128000 tokens.",
    )
    assert openai_out is not None
    assert openai_out.stop_reason == "model_length"
    assert openai_out.error is not None

    # Content-policy refusals are not context overflows and keep error=None.
    refusal_out = openai_refusal_model_output(
        "gpt-4o",
        code="content_policy_violation",
        error_type="invalid_request_error",
        message="Blocked by policy",
    )
    assert refusal_out is not None
    assert refusal_out.stop_reason == "content_filter"
    assert refusal_out.error is None

    litellm_out = litellm_error_model_output(
        "openai/gpt-4o",
        "litellm.ContextWindowExceededError: litellm.BadRequestError: OpenAIException - "
        "This model's maximum context length is 128000 tokens.\n"
        "model=gpt-4o api_base=https://internal.proxy.example",
    )
    assert litellm_out is not None
    assert litellm_out.stop_reason == "model_length"
    assert litellm_out.error == "This model's maximum context length is 128000 tokens."
    assert litellm_out.error == litellm_out.message.text
    assert "api_base=" not in litellm_out.error
    assert "litellm." not in litellm_out.error


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("dialect", "json_data"),
    [
        (
            "anthropic",
            {
                "model": "inspect",
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "hi"}],
            },
        ),
        (
            "completions",
            {
                "model": "inspect",
                "messages": [{"role": "user", "content": "hi"}],
            },
        ),
        (
            "responses",
            {
                "model": "inspect",
                "input": "hi",
            },
        ),
        (
            "google",
            {
                "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            },
        ),
    ],
)
async def test_in_process_bridge_preserves_model_length_reply(
    dialect: str, json_data: dict[str, JsonValue]
) -> None:
    """In-process bridges preserve existing SDK replies for rejected model_length outputs."""
    from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request
    from inspect_ai.agent._bridge.completions import inspect_completions_api_request
    from inspect_ai.agent._bridge.google_api import inspect_google_api_request
    from inspect_ai.agent._bridge.responses import inspect_responses_api_request

    overflow_msg = "prompt is too long: 528239 tokens > 200000 maximum"
    overflow_output = ModelOutput.from_content(
        model="mockllm/model",
        content=overflow_msg,
        stop_reason="model_length",
        error=overflow_msg,
    )
    model = get_model("mockllm/model", custom_outputs=[overflow_output])
    bridge = AgentBridge(
        state=AgentState(messages=[]),
        model_aliases={"inspect": model},
    )

    if dialect == "anthropic":
        res_a = await inspect_anthropic_api_request(json_data, None, {}, {}, bridge)
        assert res_a.stop_reason == "max_tokens"
    elif dialect == "completions":
        res_c = await inspect_completions_api_request(json_data, None, bridge)
        assert res_c.choices[0].finish_reason == "length"
    elif dialect == "responses":
        res_r = await inspect_responses_api_request(json_data, None, {}, {}, bridge)
        assert res_r.output_text == overflow_msg
    else:
        res_g = await inspect_google_api_request(
            json_data, {}, {}, bridge, requested_model="inspect"
        )
        candidates = cast(list[dict[str, Any]], res_g["candidates"])
        assert candidates[0]["finishReason"] == "MAX_TOKENS"


@pytest.mark.anyio
async def test_sandbox_bridge_empty_response_filter_edit_uses_generic_overflow_message() -> (
    None
):
    """Clearing the reply in a response_filter forwards a generic message, never raw `error`."""
    from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request

    overflow_output = ModelOutput.from_content(
        model="mockllm/model",
        content="prompt is too long: 528239 tokens > 200000 maximum",
        stop_reason="model_length",
        error="internal routing detail that must not leak",
    )
    model = get_model("mockllm/model", custom_outputs=[overflow_output])

    async def clear_reply(
        _model: Model, output: ModelOutput, _generate_input: GenerateInput
    ) -> ModelOutput:
        cleared = output.model_copy(deep=True)
        cleared.choices[0].message.content = ""
        return cleared

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        response_filter=clear_reply,
    )

    async def call_anthropic(
        json_data: dict[str, JsonValue], headers: dict[str, str] | None = None
    ) -> dict[str, JsonValue]:
        res = await inspect_anthropic_api_request(json_data, headers, {}, {}, bridge)
        return cast(dict[str, JsonValue], res.model_dump(mode="json"))

    wrapped = _forward_provider_errors(call_anthropic, bridge)
    result = await wrapped(
        {
            "model": "inspect",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": "hi"}],
        },
        None,
    )

    assert result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": CONTEXT_LENGTH_EXCEEDED_MESSAGE,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


class _FailingAsyncStream:
    """Minimal async stream context manager that fails on first iteration."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self) -> "_FailingAsyncStream":
        return self

    async def __aexit__(self, *_args: object) -> Literal[False]:
        return False

    def __aiter__(self) -> "_FailingAsyncStream":
        return self

    async def __anext__(self) -> Any:
        raise self._exc


async def _call_sandbox_bridge_anthropic(api: ModelAPI) -> dict[str, JsonValue]:
    """Run `api` through `Model`, `SandboxAgentBridge`, and `_forward_provider_errors`."""
    from inspect_ai._util.registry import (
        RegistryInfo,
        is_registry_object,
        set_registry_info,
    )
    from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request

    if not is_registry_object(api):
        set_registry_info(api, RegistryInfo(type="modelapi", name="test/model"))
    model = Model(api=api, config=GenerateConfig())
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
    )

    async def call_anthropic(
        json_data: dict[str, JsonValue], headers: dict[str, str] | None = None
    ) -> dict[str, JsonValue]:
        res = await inspect_anthropic_api_request(json_data, headers, {}, {}, bridge)
        return cast(dict[str, JsonValue], res.model_dump(mode="json"))

    wrapped = _forward_provider_errors(call_anthropic, bridge)
    return await wrapped(
        {
            "model": "inspect",
            "max_tokens": 128,
            "messages": [{"role": "user", "content": "hi"}],
        },
        None,
    )


# ---------- Byte-size rejections (must NOT forward BridgeContextLengthError) ----------


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_anthropic_413_byte_size_rejection_preserves_main_and_does_not_forward(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Anthropic HTTP 413 / SSE request_too_large keeps error=None and is not forwarded."""
    msg = "Request exceeds the maximum size"
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "request_too_large", "message": msg}}
    raw_ex = (
        _anthropic_stream_error("request_too_large", msg)
        if streaming
        else APIStatusError(msg, response=httpx2.Response(413, request=req), body=body)
    )
    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        streaming=streaming,
    )
    attempts = 0

    async def fail_request(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise raw_ex

    monkeypatch.setattr(api, "_perform_request_and_continuations", fail_request)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.error is None
    assert output.completion == msg
    assert "request_too_large" in model_call.model_dump_json()
    assert bool(api.should_retry(_normalize_stream_error(raw_ex))) is False

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert PROVIDER_ERROR_KEY not in bridge_result
    assert bridge_result["stop_reason"] == "max_tokens"


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_google_payload_size_rejection_preserves_main_and_does_not_forward(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Google 400 payload-size-in-bytes rejection keeps error=None and is not forwarded."""
    from unittest.mock import MagicMock

    from google.genai.errors import ClientError

    from inspect_ai.model._providers.google import GoogleGenAIAPI

    msg = "Request payload size exceeds the limit: 20971520 bytes."
    req = httpx2.Request("POST", "https://generativelanguage.googleapis.com/v1beta")
    ex = ClientError(
        400,
        {"error": {"code": 400, "message": msg, "status": "INVALID_ARGUMENT"}},
        httpx2.Response(400, request=req),
    )
    api = GoogleGenAIAPI(
        model_name="gemini-2.5-flash",
        base_url=None,
        api_key="test-key",
        streaming=streaming,
    )
    attempts = 0

    async def fail_call(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise ex

    mock_client = MagicMock()
    mock_client.aio.__aenter__ = AsyncMock(return_value=mock_client.aio)
    mock_client.aio.__aexit__ = AsyncMock(return_value=False)
    mock_client.aio.models.generate_content = fail_call
    mock_client.aio.models.generate_content_stream = fail_call
    monkeypatch.setattr(api, "model_client", lambda *_a, **_k: mock_client)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.error is None
    assert output.completion == ex.message
    assert msg in model_call.model_dump_json()
    assert bool(api.should_retry(ex)) is False

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert PROVIDER_ERROR_KEY not in bridge_result
    assert bridge_result["stop_reason"] == "max_tokens"


# ---------- Input context-window rejections (streamed & non-streamed) ----------


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_anthropic_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Anthropic prompt-too-long sets error and forwards in sandbox (streamed & non-streamed)."""
    from anthropic import BadRequestError as AnthropicBadRequestError

    msg = "prompt is too long: 250000 tokens > 200000 maximum"
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": msg},
    }
    raw_ex = (
        _anthropic_stream_error("invalid_request_error", msg)
        if streaming
        else AnthropicBadRequestError(
            msg, response=httpx2.Response(400, request=req), body=body
        )
    )
    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        streaming=streaming,
    )
    attempts = 0

    async def fail_request(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise raw_ex

    monkeypatch.setattr(api, "_perform_request_and_continuations", fail_request)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == msg
    assert output.error is not None
    assert msg in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": msg,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_google_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Google maximum-number-of-tokens sets error and forwards (streamed & non-streamed)."""
    from unittest.mock import MagicMock

    from google.genai.errors import ClientError

    from inspect_ai.model._providers.google import GoogleGenAIAPI

    msg = (
        "The input token count exceeds the maximum number of tokens allowed (1048576)."
    )
    req = httpx2.Request("POST", "https://generativelanguage.googleapis.com/v1beta")
    ex = ClientError(
        400,
        {"error": {"code": 400, "message": msg, "status": "INVALID_ARGUMENT"}},
        httpx2.Response(400, request=req),
    )
    api = GoogleGenAIAPI(
        model_name="gemini-2.5-flash",
        base_url=None,
        api_key="test-key",
        streaming=streaming,
    )
    attempts = 0

    async def fail_call(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise ex

    mock_client = MagicMock()
    mock_client.aio.__aenter__ = AsyncMock(return_value=mock_client.aio)
    mock_client.aio.__aexit__ = AsyncMock(return_value=False)
    mock_client.aio.models.generate_content = fail_call
    mock_client.aio.models.generate_content_stream = fail_call
    monkeypatch.setattr(api, "model_client", lambda *_a, **_k: mock_client)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == ex.message
    assert output.error == ex.message
    assert msg in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": ex.message,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("responses_api", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_openai_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, responses_api: bool, streaming: bool
) -> None:
    """OpenAI Chat Completions & Responses context_length_exceeded forward (streamed & non-streamed)."""
    from openai import APIError as OpenAIAPIError
    from openai import BadRequestError as OpenAIBadRequestError

    from inspect_ai.model._openai import OpenAIResponseError
    from inspect_ai.model._providers.openai import OpenAIAPI

    msg = "This model's maximum context length is 128000 tokens."
    body = {
        "message": msg,
        "type": "invalid_request_error",
        "code": "context_length_exceeded",
    }
    api = OpenAIAPI(
        model_name="gpt-4o",
        api_key="test-key",
        responses_api=responses_api,
        streaming=streaming,
    )
    attempts = 0
    endpoint = (
        "https://api.openai.com/v1/responses"
        if responses_api
        else "https://api.openai.com/v1/chat/completions"
    )
    req = httpx2.Request("POST", endpoint)

    if responses_api:
        if streaming:
            stream_err = OpenAIResponseError("context_length_exceeded", msg)

            async def _create_resp_stream(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                return _FailingAsyncStream(stream_err)

            monkeypatch.setattr(api.client.responses, "create", _create_resp_stream)
        else:
            bad_req = OpenAIBadRequestError(
                msg, response=httpx2.Response(400, request=req), body=body
            )

            async def _create_resp(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                raise bad_req

            monkeypatch.setattr(api.client.responses, "create", _create_resp)
    else:
        if streaming:
            chat_stream_err = OpenAIAPIError(msg, req, body=body)

            async def _create_chat_stream(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                return _FailingAsyncStream(chat_stream_err)

            monkeypatch.setattr(
                api.client.chat.completions, "create", _create_chat_stream
            )
        else:
            bad_req = OpenAIBadRequestError(
                msg, response=httpx2.Response(400, request=req), body=body
            )

            async def _create_chat(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                raise bad_req

            monkeypatch.setattr(api.client.chat.completions, "create", _create_chat)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == msg
    assert output.error == msg
    assert "context_length_exceeded" in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": msg,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@skip_if_trio
@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_bedrock_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Bedrock ValidationException input-too-long sets error and forwards (Converse & ConverseStream)."""
    from unittest.mock import MagicMock

    pytest.importorskip("aiobotocore")
    botocore_exceptions = pytest.importorskip("botocore.exceptions")
    ClientError = botocore_exceptions.ClientError

    from inspect_ai.model._providers.bedrock import BedrockAPI

    raw_msg = "Input is too long for requested model."
    error_code = "validationException" if streaming else "ValidationException"
    err = ClientError(
        {"Error": {"Code": error_code, "Message": raw_msg}},
        "ConverseStream" if streaming else "Converse",
    )
    api = BedrockAPI(
        model_name="anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=None,
        streaming=streaming,
    )
    attempts = 0

    async def fail_converse(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise err

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.converse = fail_converse
    mock_client.converse_stream = fail_converse

    mock_session = MagicMock()
    mock_session.create_client.return_value = mock_client
    monkeypatch.setattr(api, "session", mock_session)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == raw_msg.lower()
    assert output.error == raw_msg.lower()
    assert raw_msg in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": raw_msg.lower(),
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@skip_if_trio
@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_grok_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Grok gRPC INVALID_ARGUMENT [input_too_large] sets error and forwards (streamed & non-streamed)."""
    from unittest.mock import MagicMock

    pytest.importorskip("grpc")
    pytest.importorskip("xai_sdk")
    import grpc

    from inspect_ai.model._providers.grok import GrokAPI

    details = (
        "Failed to start sampling: [input_too_large] "
        "The prompt is too long for this model's context window"
    )

    class _FakeRpcError(grpc.RpcError):
        def code(self) -> Any:
            return grpc.StatusCode.INVALID_ARGUMENT

        def details(self) -> str:
            return details

    api = GrokAPI(model_name="grok-4.6", api_key="test-key", streaming=streaming)
    attempts = 0

    async def fail_sample() -> Any:
        nonlocal attempts
        attempts += 1
        raise _FakeRpcError()

    def fail_stream() -> Any:
        nonlocal attempts
        attempts += 1
        return _FailingAsyncStream(_FakeRpcError())

    mock_chat = MagicMock()
    mock_chat.sample = fail_sample
    mock_chat.stream = fail_stream

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.chat.create.return_value = mock_chat
    monkeypatch.setattr(api, "model_client", lambda *_a, **_k: mock_client)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == details
    assert output.error == details
    assert "input_too_large" in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": details,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_groq_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Groq 400 context_length_exceeded and mid-stream reduce-the-length forward in sandbox."""
    import httpx

    pytest.importorskip("groq")
    import groq

    from inspect_ai.model._providers.groq import GroqAPI

    api = GroqAPI(
        model_name="llama-3.3-70b-versatile",
        api_key="test-key",
        streaming=streaming,
    )
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    attempts = 0

    if streaming:
        msg = "Please reduce the length of the messages or completion."
        body = {"error": {"message": msg, "type": "invalid_request_error"}}
        stream_err = groq.APIError(msg, req, body=body)

        async def _create_stream(**_kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            return _FailingAsyncStream(stream_err)

        monkeypatch.setattr(api.client.chat.completions, "create", _create_stream)
    else:
        msg = "This model's maximum context length is 131072 tokens."
        body = {
            "error": {
                "message": msg,
                "type": "invalid_request_error",
                "code": "context_length_exceeded",
            }
        }
        bad_req = groq.BadRequestError(
            msg, response=httpx.Response(400, request=req), body=body
        )

        async def _create(**_kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            raise bad_req

        monkeypatch.setattr(api.client.chat.completions, "create", _create)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == msg
    assert output.error == msg
    assert msg in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": msg,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
async def test_mistral_context_window_rejection_forwards_in_sandbox(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """Mistral 400 maximum-context-length sets error and forwards (streamed & non-streamed)."""
    import json
    from unittest.mock import MagicMock

    mistral_errors = pytest.importorskip("mistralai.client.errors")
    SDKError = mistral_errors.SDKError

    from inspect_ai.model._providers import mistral as mistral_module
    from inspect_ai.model._providers.mistral import MistralAPI

    msg = "This model's maximum context length is 32768 tokens."
    body_json = json.dumps({"message": msg})
    req = httpx2.Request("POST", "https://api.mistral.ai/v1/chat/completions")
    sdk_err = SDKError(
        msg,
        httpx2.Response(400, request=req, text=body_json),
        body=body_json,
    )
    api = MistralAPI(
        model_name="mistral/mistral-small-latest",
        api_key="test-key",
        conversation_api=False,
        streaming=streaming,
    )
    attempts = 0

    async def fail_mistral(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise sdk_err

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.sdk_configuration.async_client = httpx2.AsyncClient()
    mock_client.chat.complete_async = fail_mistral
    mock_client.chat.stream_async = fail_mistral
    monkeypatch.setattr(mistral_module, "Mistral", lambda **_kwargs: mock_client)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == msg
    assert output.error == msg
    assert msg in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": msg,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("responses_api", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_litellm_proxy_context_window_forwards_clean_error_and_preserves_model_call(
    monkeypatch: pytest.MonkeyPatch, responses_api: bool, streaming: bool
) -> None:
    """LiteLLM Proxy forwards clean upstream error in sandbox while preserving raw ModelCall."""
    from openai import APIError as OpenAIAPIError
    from openai import BadRequestError as OpenAIBadRequestError

    from inspect_ai.model._openai import OpenAIResponseError
    from inspect_ai.model._providers.litellm_proxy import LiteLLMProxyAPI

    upstream_msg = "prompt is too long: 250000 tokens > 200000 maximum"
    raw_msg = (
        "litellm.ContextWindowExceededError: litellm.BadRequestError: "
        f"AnthropicError - {upstream_msg}"
        "\nmodel=internal/claude api_base=https://internal.proxy.example/v1"
        "\n\nLiteLLM: model group 'g' failed with the error above."
    )
    raw_body = {
        "message": raw_msg,
        "type": "invalid_request_error",
        "code": "400",
    }
    api = LiteLLMProxyAPI(
        model_name="openai/gpt-5" if responses_api else "claude-test",
        base_url="http://proxy.local/v1",
        api_key="test-key",
        responses_api=responses_api,
        stream=streaming,
        model_info=False,
    )
    attempts = 0
    endpoint = (
        "http://proxy.local/v1/responses"
        if responses_api
        else "http://proxy.local/v1/chat/completions"
    )
    req = httpx2.Request("POST", endpoint)

    if responses_api:
        if streaming:
            resp_stream_err = OpenAIResponseError("invalid_request_error", raw_msg)

            async def _create_resp_stream(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                return _FailingAsyncStream(resp_stream_err)

            monkeypatch.setattr(api.client.responses, "create", _create_resp_stream)
        else:
            bad_req = OpenAIBadRequestError(
                f"Error code: 400 - {raw_msg}",
                response=httpx2.Response(400, request=req),
                body=raw_body,
            )

            async def _create_resp(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                raise bad_req

            monkeypatch.setattr(api.client.responses, "create", _create_resp)
    else:
        if streaming:
            chat_stream_err = OpenAIAPIError(raw_msg, req, body=raw_body)

            async def _create_chat_stream(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                return _FailingAsyncStream(chat_stream_err)

            monkeypatch.setattr(
                api.client.chat.completions, "create", _create_chat_stream
            )
        else:
            bad_req = OpenAIBadRequestError(
                f"Error code: 400 - {raw_msg}",
                response=httpx2.Response(400, request=req),
                body=raw_body,
            )

            async def _create_chat(**_kwargs: Any) -> Any:
                nonlocal attempts
                attempts += 1
                raise bad_req

            monkeypatch.setattr(api.client.chat.completions, "create", _create_chat)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == upstream_msg
    assert output.error == upstream_msg
    assert "api_base=" not in output.error
    assert "LiteLLM: model group" not in output.error
    assert "LiteLLM: model group" in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": upstream_msg,
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "openai_compatible_input_length",
        "cloudflare_403",
        "cloudflare_413",
        "deepseek",
        "moonshot",
        "sglang",
        "together_inputs_max_new_tokens",
        "together_context_length",
        "vllm_maximum_context_length",
        "vllm_negative_max_tokens",
    ],
)
async def test_openai_compatible_family_context_window_preserves_main_and_forwards(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, case: str
) -> None:
    """OpenAI-compatible providers preserve main's completion and set error on input overflow."""
    from openai import APIStatusError as OpenAIAPIStatusError
    from openai import BadRequestError as OpenAIBadRequestError
    from openai import PermissionDeniedError as OpenAIPermissionDeniedError

    from inspect_ai.model._providers.cloudflare import CloudFlareAPI
    from inspect_ai.model._providers.deepseek import DeepSeekAPI
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
    from inspect_ai.model._providers.sglang import SGLangAPI
    from inspect_ai.model._providers.together import TogetherAIAPI
    from inspect_ai.model._providers.vllm import VLLMAPI

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-1")
    monkeypatch.setenv("TOGETHER_API_KEY", "test-key")

    req = httpx2.Request("POST", "https://api.example/v1/chat/completions")
    api: OpenAICompatibleAPI
    exc: OpenAIAPIStatusError
    expected_completion: str

    if case == "openai_compatible_input_length":
        api = OpenAICompatibleAPI(
            model_name="deepinfra/llama",
            base_url="https://api.example/v1",
            api_key="test-key",
            stream=streaming,
        )
        msg = "Error code: 400 - Requested input length 90000 exceeds maximum 32768"
        exc = OpenAIBadRequestError(
            msg,
            response=httpx2.Response(400, request=req),
            body={"message": msg},
        )
        expected_completion = str(exc)
    elif case in ("cloudflare_403", "cloudflare_413"):
        status = 403 if case == "cloudflare_403" else 413
        api = CloudFlareAPI(
            model_name="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            stream=streaming,
        )
        msg = f"Error code: {status} - Prompt exceeds context window limit"
        exc = (
            OpenAIPermissionDeniedError(
                msg,
                response=httpx2.Response(403, request=req),
                body={"errors": [{"message": "Prompt exceeds context window limit"}]},
            )
            if status == 403
            else OpenAIAPIStatusError(
                msg,
                response=httpx2.Response(413, request=req),
                body={"errors": [{"message": "Prompt exceeds context window limit"}]},
            )
        )
        expected_completion = str(exc)
    elif case == "deepseek":
        api = DeepSeekAPI(model_name="deepseek-v4-flash", stream=streaming)
        msg = "Error code: 400 - This model's maximum context length is 65536 tokens."
        exc = OpenAIBadRequestError(
            msg,
            response=httpx2.Response(400, request=req),
            body={"error": {"message": "short body msg"}},
        )
        expected_completion = exc.message
    elif case == "moonshot":
        api = MoonshotAPI(model_name="kimi-k3", stream=streaming)
        msg = "Error code: 400 - Invalid request: Your request exceeded model token limit: 262144"
        exc = OpenAIBadRequestError(
            msg,
            response=httpx2.Response(400, request=req),
            body={"error": {"message": "short body msg"}},
        )
        expected_completion = exc.message
    elif case == "sglang":
        api = SGLangAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct",
            base_url="http://localhost:30000/v1",
            api_key="test-key",
            stream=streaming,
        )
        msg = "This model's maximum context length is 32768 tokens."
        exc = OpenAIBadRequestError(
            f"Error code: 400 - {msg}",
            response=httpx2.Response(400, request=req),
            body={"message": msg},
        )
        expected_completion = msg
    elif case in ("together_inputs_max_new_tokens", "together_context_length"):
        api = TogetherAIAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct",
            stream=streaming,
        )
        msg = (
            "Input validation error: `inputs` tokens + `max_new_tokens` must be <= 32768."
            if case == "together_inputs_max_new_tokens"
            else "Requested tokens exceed context length of 32768."
        )
        exc = OpenAIBadRequestError(
            msg,
            response=httpx2.Response(
                400, request=req, json={"error": {"message": msg}}
            ),
            body={"error": {"message": msg}},
        )
        expected_completion = msg
    else:
        vllm_api = VLLMAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct",
            base_url="http://localhost:8000/v1",
            api_key="test-key",
            stream=streaming,
        )
        vllm_api._resolve_server()
        monkeypatch.setattr(vllm_api, "_register_context_window", AsyncMock())
        api = vllm_api
        msg = (
            "This model's maximum context length is 32768 tokens."
            if case == "vllm_maximum_context_length"
            else "max_tokens must be at least 1, got -12."
        )
        exc = OpenAIBadRequestError(
            f"Error code: 400 - {msg}",
            response=httpx2.Response(400, request=req),
            body={"message": msg},
        )
        expected_completion = msg

    attempts = 0

    async def fail_create(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise exc

    monkeypatch.setattr(api.client.chat.completions, "create", fail_create)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == expected_completion
    assert output.error == expected_completion
    assert model_call.response is not None

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert bridge_result[PROVIDER_ERROR_KEY] == {
        "status": 400,
        "message": expected_completion.strip(),
        "code": CONTEXT_LENGTH_EXCEEDED_CODE,
    }


# ---------- Non-context-window errors preserving main's behavior ----------


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("provider", ["together", "vllm"])
async def test_output_param_validation_errors_preserve_main_and_do_not_forward(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, provider: str
) -> None:
    """Together/vLLM output-parameter validation errors keep error=None and are not forwarded."""
    from openai import BadRequestError as OpenAIBadRequestError

    from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
    from inspect_ai.model._providers.together import TogetherAIAPI
    from inspect_ai.model._providers.vllm import VLLMAPI

    monkeypatch.setenv("TOGETHER_API_KEY", "test-key")
    req = httpx2.Request("POST", "https://api.example/v1/chat/completions")
    api: OpenAICompatibleAPI

    if provider == "together":
        api = TogetherAIAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct",
            stream=streaming,
        )
        msg = "max_new_tokens must be positive"
        exc = OpenAIBadRequestError(
            msg,
            response=httpx2.Response(
                400, request=req, json={"error": {"message": msg}}
            ),
            body={"error": {"message": msg}},
        )
    else:
        vllm_api = VLLMAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct",
            base_url="http://localhost:8000/v1",
            api_key="test-key",
            stream=streaming,
        )
        vllm_api._resolve_server()
        monkeypatch.setattr(vllm_api, "_register_context_window", AsyncMock())
        api = vllm_api
        msg = "max_tokens must be at least 1, got 0."
        exc = OpenAIBadRequestError(
            f"Error code: 400 - {msg}",
            response=httpx2.Response(400, request=req),
            body={"message": msg},
        )

    attempts = 0

    async def fail_create(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise exc

    monkeypatch.setattr(api.client.chat.completions, "create", fail_create)

    result = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=128),
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert attempts == 1
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == msg
    assert output.error is None
    assert msg in model_call.model_dump_json()

    bridge_result = await _call_sandbox_bridge_anthropic(api)
    assert attempts == 2
    assert PROVIDER_ERROR_KEY not in bridge_result
    assert bridge_result["stop_reason"] == "max_tokens"


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("status_code", [413, 422])
async def test_openai_responses_413_and_422_raise_unchanged_as_on_main(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, status_code: int
) -> None:
    """OpenAI Responses 413 and 422 keep raising unchanged (not converted to model_length)."""
    from openai import APIStatusError as OpenAIAPIStatusError
    from openai import UnprocessableEntityError as OpenAIUnprocessableEntityError

    from inspect_ai.model._providers.openai import OpenAIAPI

    api = OpenAIAPI(
        model_name="gpt-4o",
        api_key="test-key",
        responses_api=True,
        streaming=streaming,
    )
    req = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    msg = (
        "Request entity too large"
        if status_code == 413
        else "Unprocessable entity: invalid input"
    )
    body = {"message": msg, "type": "invalid_request_error", "code": str(status_code)}
    exc: OpenAIAPIStatusError = (
        OpenAIUnprocessableEntityError(
            msg, response=httpx2.Response(422, request=req), body=body
        )
        if status_code == 422
        else OpenAIAPIStatusError(
            msg, response=httpx2.Response(413, request=req), body=body
        )
    )

    async def fail_create(**_kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(api.client.responses, "create", fail_create)

    with pytest.raises(type(exc)) as exc_info:
        await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(max_tokens=128),
        )
    assert exc_info.value.status_code == status_code
    assert bool(api.should_retry(exc)) is False


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("provider", ["cloudflare", "groq", "mistral"])
async def test_non_context_413_errors_not_converted_to_model_length(
    monkeypatch: pytest.MonkeyPatch, streaming: bool, provider: str
) -> None:
    """Cloudflare, Groq, and Mistral non-context HTTP 413 preserve main's exception handling."""
    import json
    from unittest.mock import MagicMock

    from openai import APIStatusError as OpenAIAPIStatusError

    from inspect_ai.model._providers.cloudflare import CloudFlareAPI

    msg = "Request entity too large"

    if provider == "cloudflare":
        monkeypatch.setenv("CLOUDFLARE_API_KEY", "test-key")
        monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-1")
        api = CloudFlareAPI(
            model_name="@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            stream=streaming,
        )
        req = httpx2.Request("POST", "https://api.cloudflare.com/client/v4/ai")
        exc = OpenAIAPIStatusError(
            f"Error code: 413 - {msg}",
            response=httpx2.Response(413, request=req),
            body={"errors": [{"message": msg}]},
        )

        async def fail_cf(**_kwargs: Any) -> Any:
            raise exc

        monkeypatch.setattr(api.client.chat.completions, "create", fail_cf)
        result = await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(max_tokens=128),
        )
        assert isinstance(result, tuple)
        handled, _ = result
        assert handled is exc
        assert not isinstance(handled, ModelOutput)
        assert bool(api.should_retry(exc)) is False

        bridge_result = await _call_sandbox_bridge_anthropic(api)
        payload = cast(dict[str, JsonValue], bridge_result[PROVIDER_ERROR_KEY])
        assert payload.get("code") != CONTEXT_LENGTH_EXCEEDED_CODE

    elif provider == "groq":
        import httpx

        pytest.importorskip("groq")
        import groq

        from inspect_ai.model._providers.groq import GroqAPI

        groq_api = GroqAPI(
            model_name="llama-3.3-70b-versatile",
            api_key="test-key",
            streaming=streaming,
        )
        groq_req = httpx.Request(
            "POST", "https://api.groq.com/openai/v1/chat/completions"
        )
        groq_exc = groq.APIStatusError(
            msg,
            response=httpx.Response(413, request=groq_req),
            body={"error": {"message": msg}},
        )

        async def fail_groq(**_kwargs: Any) -> Any:
            raise groq_exc

        monkeypatch.setattr(groq_api.client.chat.completions, "create", fail_groq)
        result = await groq_api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(max_tokens=128),
        )
        assert isinstance(result, tuple)
        handled, _ = result
        assert handled is groq_exc
        assert not isinstance(handled, ModelOutput)
        assert bool(groq_api.should_retry(groq_exc)) is False

        bridge_result = await _call_sandbox_bridge_anthropic(groq_api)
        payload = cast(dict[str, JsonValue], bridge_result[PROVIDER_ERROR_KEY])
        assert payload.get("code") != CONTEXT_LENGTH_EXCEEDED_CODE

    else:
        mistral_errors = pytest.importorskip("mistralai.client.errors")
        SDKError = mistral_errors.SDKError

        from inspect_ai.model._providers import mistral as mistral_module
        from inspect_ai.model._providers.mistral import MistralAPI

        body_json = json.dumps({"message": msg})
        req = httpx2.Request("POST", "https://api.mistral.ai/v1/chat/completions")
        sdk_err = SDKError(
            msg,
            httpx2.Response(413, request=req, text=body_json),
            body=body_json,
        )
        mistral_api = MistralAPI(
            model_name="mistral/mistral-small-latest",
            api_key="test-key",
            conversation_api=False,
            streaming=streaming,
        )

        async def fail_mistral(**_kwargs: Any) -> Any:
            raise sdk_err

        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = False
        mock_client.sdk_configuration.async_client = httpx2.AsyncClient()
        mock_client.chat.complete_async = fail_mistral
        mock_client.chat.stream_async = fail_mistral
        monkeypatch.setattr(mistral_module, "Mistral", lambda **_kwargs: mock_client)

        with pytest.raises(SDKError) as exc_info:
            await mistral_api.generate(
                input=[ChatMessageUser(content="hello")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(max_tokens=128),
            )
        assert exc_info.value.status_code == 413
        assert bool(mistral_api.should_retry(sdk_err)) is False

        bridge_result = await _call_sandbox_bridge_anthropic(mistral_api)
        payload = cast(dict[str, JsonValue], bridge_result[PROVIDER_ERROR_KEY])
        assert payload.get("code") != CONTEXT_LENGTH_EXCEEDED_CODE
