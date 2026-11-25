"""Unit, integration, dual-backend, and live tests for Google Interactions API."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
import google.genai._interactions_errors as interactions_errors
import httpx
import pytest
from google.genai.errors import ContinuationInterruptedError
from test_helpers.utils import skip_if_no_google, skip_if_no_vertex

from inspect_ai import Task, eval
from inspect_ai._util.content import ContentReasoning
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    GenerateConfig,
    StreamEvent,
    StreamReasoningEvent,
    StreamToolCallEvent,
    get_model,
)
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._providers.google import GoogleGenAIAPI
from inspect_ai.model._providers.google_interactions import (
    GoogleInteractionsError,
    _InteractionsStreamAccumulator,
    is_interactions_auth_failure,
    should_retry_interactions_error,
)
from inspect_ai.tool import ToolCall, ToolInfo, ToolParam, ToolParams, tool


class _StubTransport(httpx.AsyncBaseTransport):
    """Deterministic in-memory httpx transport for Interactions API tests."""

    def __init__(
        self,
        responses: list[httpx.Response | Callable[[httpx.Request], httpx.Response]],
    ) -> None:
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict[str, Any] | None] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raw = request.content
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
                self.bodies.append(parsed if isinstance(parsed, dict) else None)
            except Exception:
                self.bodies.append(None)
        else:
            self.bodies.append(None)
        if not self._responses:
            raise AssertionError(
                f"Unexpected HTTP request {request.method} {request.url}"
            )
        nxt = self._responses.pop(0)
        return nxt(request) if callable(nxt) else nxt


def _json_response(
    payload: dict[str, Any],
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    hdrs = {"content-type": "application/json", **(headers or {})}
    return httpx.Response(
        status_code=status_code,
        headers=hdrs,
        content=json.dumps(payload).encode("utf-8"),
    )


def _sse_response(events: list[dict[str, Any]]) -> httpx.Response:
    chunks = [f"data: {json.dumps(ev)}\n\n".encode("utf-8") for ev in events] + [
        b"data: [DONE]\n\n"
    ]

    class _ByteStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

    return httpx.Response(
        status_code=200,
        headers={"content-type": "text/event-stream"},
        stream=_ByteStream(),
    )


def _make_interaction(
    *,
    interaction_id: str = "int_1",
    model: str = "gemini-4-hydrogen",
    status: str = "completed",
    text: str = "Hello from Interactions!",
    steps: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": interaction_id,
        "object": "interaction",
        "model": model,
        "status": status,
        "steps": (
            steps
            if steps is not None
            else [{"type": "model_output", "content": [{"type": "text", "text": text}]}]
        ),
        "usage": (
            usage
            if usage is not None
            else {
                "total_input_tokens": 20,
                "initial_input_tokens": 20,
                "total_cached_tokens": 0,
                "total_output_tokens": 8,
                "total_thought_tokens": 4,
                "total_tool_use_tokens": 0,
                "total_tokens": 32,
            }
        ),
    }
    body.update(extra)
    return body


def _patch_default_async_client(
    monkeypatch: pytest.MonkeyPatch, transport: _StubTransport
) -> None:
    def _factory(**_kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(
        "inspect_ai.model._providers.google.default_async_client", _factory
    )


# ---------------------------------------------------------------------------
# Routing, Validation & Provider Contract Tests
# ---------------------------------------------------------------------------


def test_routing_and_validation_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    cfg = GenerateConfig()

    api_default = GoogleGenAIAPI("gemini-4-hydrogen", None, None, cfg)
    assert api_default.uses_interactions_api([], cfg) is False
    assert api_default.supports_xhigh_thinking() is True
    assert api_default.tool_result_documents() is False
    assert api_default.tools_required() is False

    api_true = GoogleGenAIAPI(
        "gemini-4-hydrogen", None, None, cfg, interactions_api=True
    )
    assert api_true.uses_interactions_api([], cfg) is True
    assert api_true.tool_result_documents() is True
    assert api_true.tools_required() is True

    api_false = GoogleGenAIAPI(
        "gemini-4-hydrogen",
        None,
        None,
        cfg,
        interactions_api=False,
        interactions_store=True,
        background=True,
    )
    assert (
        api_false.uses_interactions_api(
            [], GenerateConfig(extra_body={"previous_interaction_id": "prev_1"})
        )
        is False
    )

    api_auto_store = GoogleGenAIAPI(
        "gemini-4-hydrogen", None, None, cfg, interactions_store=True
    )
    assert api_auto_store.uses_interactions_api([], cfg) is True

    api_auto_bg = GoogleGenAIAPI("gemini-4-hydrogen", None, None, cfg, background=True)
    assert api_auto_bg.uses_interactions_api([], cfg) is True

    # Auto-route on Interactions-only extra_body
    assert (
        api_default.uses_interactions_api(
            [], GenerateConfig(extra_body={"previous_interaction_id": "int_p"})
        )
        is True
    )

    # Contradictory background=True + interactions_store=False rejected
    with pytest.raises(ValueError, match="background=True"):
        GoogleGenAIAPI(
            "gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=True,
            background=True,
            interactions_store=False,
        )

    # Invalid service_tier rejected
    with pytest.raises(ValueError, match="service_tier"):
        GoogleGenAIAPI(
            "gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=True,
            service_tier="invalid-tier",
        )


def test_vertex_location_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-proj")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    cfg = GenerateConfig()

    # GenerateContent still allows single-region locations
    gc_api = GoogleGenAIAPI("vertex/gemini-4-hydrogen", None, None, cfg)
    assert gc_api.is_vertex() is True

    # Interactions API rejects single-region locations eagerly
    with pytest.raises(ValueError, match="us-central1"):
        GoogleGenAIAPI(
            "vertex/gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=True,
        )

    for valid_loc in ("global", "us", "eu"):
        api = GoogleGenAIAPI(
            "vertex/gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=True,
            location=valid_loc,
        )
        assert api.is_vertex() is True


def test_retry_and_auth_classification() -> None:
    req = httpx.Request(
        "POST", "https://generativelanguage.googleapis.com/v1beta/interactions"
    )

    def _status_err(
        cls: type[interactions_errors.APIStatusError],
        code: int,
        msg: str = "err",
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> interactions_errors.APIStatusError:
        resp = httpx.Response(code, headers=headers or {}, request=req)
        return cls(msg, response=resp, body=body)

    api = GoogleGenAIAPI.__new__(GoogleGenAIAPI)

    # Auth 401
    auth_err = _status_err(interactions_errors.AuthenticationError, 401, "unauth")
    assert is_interactions_auth_failure(auth_err) is True
    assert api.is_auth_failure(auth_err) is True
    dec_401 = should_retry_interactions_error(auth_err)
    assert dec_401 is not None and dec_401.retry is False

    # OAuth 401 becomes transient via GoogleGenAIAPI.should_retry
    api._oauth = True
    oauth_dec = api.should_retry(auth_err)
    assert isinstance(oauth_dec, RetryDecision) and oauth_dec.retry is True
    api._oauth = False

    # Rate limit 429 + Retry-After
    rl_err = _status_err(
        interactions_errors.RateLimitError,
        429,
        "rate limited",
        headers={"Retry-After": "2"},
    )
    dec_429 = should_retry_interactions_error(rl_err)
    assert dec_429 is not None
    assert dec_429.retry is True
    assert dec_429.kind == "rate_limit"
    assert dec_429.retry_after == 2.0

    # 503 RESOURCE_EXHAUSTED -> rate_limit; plain 503 -> transient
    s503_rl = _status_err(
        interactions_errors.InternalServerError,
        503,
        "RESOURCE_EXHAUSTED",
    )
    dec_503_rl = should_retry_interactions_error(s503_rl)
    assert dec_503_rl is not None and dec_503_rl.kind == "rate_limit"

    s503_plain = _status_err(
        interactions_errors.InternalServerError, 503, "UNAVAILABLE"
    )
    dec_503 = should_retry_interactions_error(s503_plain)
    assert dec_503 is not None and dec_503.kind == "transient"

    # BadRequest 400 -> never retry
    bad_err = _status_err(interactions_errors.BadRequestError, 400, "bad")
    dec_400 = should_retry_interactions_error(bad_err)
    assert dec_400 is not None and dec_400.retry is False

    # Timeout & Connection -> transient
    assert (
        should_retry_interactions_error(
            interactions_errors.APITimeoutError(request=req)
        )
        == RetryDecision.transient()
    )
    assert (
        should_retry_interactions_error(
            interactions_errors.APIConnectionError(request=req)
        )
        == RetryDecision.transient()
    )

    # ContinuationInterruptedError inherits cause retryability
    cont_retry = ContinuationInterruptedError("interrupted")
    cont_retry.__cause__ = s503_plain
    dec_cont_ret = should_retry_interactions_error(cont_retry)
    assert dec_cont_ret is not None and dec_cont_ret.retry is True

    cont_bad = ContinuationInterruptedError("bad cont")
    cont_bad.__cause__ = bad_err
    dec_cont_bad = should_retry_interactions_error(cont_bad)
    assert dec_cont_bad is not None and dec_cont_bad.retry is False

    # GoogleInteractionsError retryable vs non-retryable
    assert (
        should_retry_interactions_error(
            GoogleInteractionsError("transient", code="internal", retryable=True)
        )
        == RetryDecision.transient()
    )
    assert (
        should_retry_interactions_error(
            GoogleInteractionsError("safety", code="safety", retryable=False)
        )
        == RetryDecision.no()
    )


# ---------------------------------------------------------------------------
# End-to-End Mocked Transport Integration Tests (asyncio + trio)
# ---------------------------------------------------------------------------


async def test_interactions_gemini_unary_and_trio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", text="42"))]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate("What is 6 * 7?")

    assert out.completion == "42"
    assert out.response_id is None  # empty string normalized to None
    assert out.stop_reason == "stop"
    assert out.usage is not None
    assert out.usage.input_tokens == 20
    assert out.usage.output_tokens == 12
    assert out.usage.reasoning_tokens == 4
    assert out.usage.total_tokens == 32
    assert len(transport.requests) == 1
    assert "/v1beta/interactions" in str(transport.requests[0].url)
    assert transport.bodies[0] is not None
    assert transport.bodies[0]["store"] is False
    assert transport.requests[0].headers.get("x-irid")


async def test_interactions_streaming_reasoning_text_and_tool_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    sse = _sse_response(
        [
            {
                "event_type": "interaction.created",
                "interaction": {"id": "int_s1", "model": "gemini-4-hydrogen"},
            },
            {"event_type": "step.start", "index": 0, "step": {"type": "thought"}},
            {
                "event_type": "step.delta",
                "index": 0,
                "delta": {
                    "type": "thought_summary",
                    "content": {"type": "text", "text": "Thinking..."},
                },
            },
            {
                "event_type": "step.delta",
                "index": 0,
                "delta": {"type": "thought_signature", "signature": "sig_stream"},
            },
            {"event_type": "step.stop", "index": 0},
            {
                "event_type": "step.start",
                "index": 1,
                "step": {
                    "type": "function_call",
                    "id": "call_1",
                    "name": "lookup",
                    "arguments": {},
                },
            },
            {
                "event_type": "step.delta",
                "index": 1,
                "delta": {"type": "arguments_delta", "arguments": '{"k": "v"}'},
            },
            {"event_type": "step.stop", "index": 1},
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "int_s1",
                    "status": "requires_action",
                    "model": "gemini-4-hydrogen",
                    "usage": {
                        "total_input_tokens": 10,
                        "total_output_tokens": 5,
                        "total_thought_tokens": 3,
                        "total_tokens": 18,
                    },
                },
            },
        ]
    )
    transport = _StubTransport([sse])
    _patch_default_async_client(monkeypatch, transport)

    seen: list[StreamEvent] = []

    async def on_stream(ev: StreamEvent) -> None:
        seen.append(ev)

    lookup_tool = ToolInfo(
        name="lookup",
        description="Look up key",
        parameters=ToolParams(properties={"k": ToolParam(type="string")}),
    )

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate(
            "Look up v", tools=[lookup_tool], on_stream=on_stream
        )

    assert out.stop_reason == "tool_calls"
    assert out.message.tool_calls == [
        ToolCall(id="call_1", function="lookup", arguments={"k": "v"})
    ]
    assert any(
        isinstance(e, StreamReasoningEvent) and "Thinking..." in e.reasoning
        for e in seen
    )
    assert any(
        isinstance(e, StreamToolCallEvent) and e.function == "lookup" for e in seen
    )
    reasoning_blocks = [
        c for c in out.message.content_list if isinstance(c, ContentReasoning)
    ]
    assert len(reasoning_blocks) == 1
    assert reasoning_blocks[0].signature == "sig_stream"


async def test_interactions_background_poll_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    poll_seen = anyio.Event()

    def _on_get(_req: httpx.Request) -> httpx.Response:
        poll_seen.set()
        return _json_response(
            _make_interaction(interaction_id="int_bg_1", status="in_progress", steps=[])
        )

    transport = _StubTransport(
        [
            _json_response(
                _make_interaction(
                    interaction_id="int_bg_1", status="in_progress", steps=[]
                )
            ),
            _on_get,
            _json_response(
                _make_interaction(
                    interaction_id="int_bg_1", status="cancelled", steps=[]
                )
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    async def _run() -> None:
        async with get_model(
            "google/gemini-4-hydrogen",
            interactions_api=True,
            background=True,
            memoize=False,
        ) as model:
            await model.generate("Long work")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(_run)
            await poll_seen.wait()
            tg.cancel_scope.cancel()

    methods_paths = [(r.method, r.url.path) for r in transport.requests]
    assert methods_paths[0][0] == "POST"
    assert methods_paths[1] == ("GET", "/v1beta/interactions/int_bg_1")
    assert methods_paths[-1] == ("POST", "/v1beta/interactions/int_bg_1/cancel")


async def test_interactions_http400_safety_and_context_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    transport = _StubTransport(
        [
            _json_response(
                {"error": {"code": "safety", "message": "Prompt blocked"}},
                status_code=400,
            ),
            _json_response(
                {
                    "error": {
                        "code": "content_blocked",
                        "message": (
                            "Input blocked: This request was blocked by Gemini's filters."
                        ),
                    }
                },
                status_code=400,
            ),
            _json_response(
                {
                    "error": {
                        "code": "invalid_argument",
                        "message": "Input exceeds maximum number of tokens allowed",
                    }
                },
                status_code=400,
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out_safety = await model.generate(
            "blocked", config=GenerateConfig(max_retries=2)
        )
        out_content_blocked = await model.generate(
            "blocked by filter", config=GenerateConfig(max_retries=2)
        )
        out_length = await model.generate(
            "too long", config=GenerateConfig(max_retries=2)
        )

    assert len(transport.requests) == 3  # zero retries on any 400
    assert out_safety.stop_reason == "content_filter"
    assert out_content_blocked.stop_reason == "content_filter"
    assert out_content_blocked.choices[0].stop_details is not None
    assert out_content_blocked.choices[0].stop_details.type == "content_blocked"
    assert out_length.stop_reason == "model_length"


async def test_interactions_400_safety_settings_validation_raises_not_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 400 mentioning 'safety_settings' is a validation error, not content_filter."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    transport = _StubTransport(
        [
            _json_response(
                {
                    "error": {
                        "code": "invalid_request",
                        "message": (
                            "The value 'block_none' is not supported for "
                            "'safety_settings[4].threshold' on the Gemini API."
                        ),
                    }
                },
                status_code=400,
            )
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        with pytest.raises(RuntimeError) as exc_info:
            await model.generate("hello", config=GenerateConfig(max_retries=2))

    assert isinstance(exc_info.value.__cause__, interactions_errors.BadRequestError)
    assert len(transport.requests) == 1


async def test_interactions_stream_accumulator_multihop() -> None:
    acc = _InteractionsStreamAccumulator()
    await acc.process_event(
        {"event_type": "interaction.created", "interaction": {"id": "h1"}}
    )
    await acc.process_event(
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "model_output", "content": []},
        }
    )
    await acc.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "text", "text": "A "},
        }
    )
    await acc.process_event({"event_type": "step.stop", "index": 0})
    await acc.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "h1",
                "status": "requires_continuation",
                "usage": {
                    "total_input_tokens": 100,
                    "initial_input_tokens": 100,
                    "total_output_tokens": 10,
                    "total_tokens": 110,
                },
            },
        }
    )
    assert acc.terminal_interaction is None
    await acc.process_event(
        {"event_type": "interaction.created", "interaction": {"id": "h2"}}
    )
    await acc.process_event(
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "model_output", "content": []},
        }
    )
    await acc.process_event(
        {"event_type": "step.delta", "index": 0, "delta": {"type": "text", "text": "B"}}
    )
    await acc.process_event({"event_type": "step.stop", "index": 0})
    await acc.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "h2",
                "status": "completed",
                "usage": {
                    "total_input_tokens": 120,
                    "total_output_tokens": 15,
                    "total_tokens": 135,
                },
            },
        }
    )
    assert acc.terminal_interaction is not None
    assert acc.first_hop_input_tokens == 100
    assert acc.terminal_interaction["continuation_ids"] == ["h1", "h2"]
    assert acc.terminal_interaction["usage"]["total_input_tokens"] == 220
    assert acc.terminal_interaction["usage"]["total_output_tokens"] == 25
    assert len(acc.terminal_interaction["steps"]) == 2


async def test_interactions_sdk_retries_disabled_no_multiplication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactions client suppresses SDK retries so Inspect owns retry budgets."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", None, None, GenerateConfig(), interactions_api=True
    )
    client = api.model_client(
        api._http_options(GenerateConfig(), for_interactions=True),
        for_interactions=True,
    )
    retry_cfg = client.aio.interactions.sdk_configuration.retry_config
    assert retry_cfg is not None
    assert getattr(retry_cfg, "max_retries", None) == 0

    transport = _StubTransport(
        [
            _json_response(
                {"error": {"code": "internal", "message": "transient 500"}},
                status_code=500,
            ),
            _json_response(_make_interaction(interaction_id="", text="recovered")),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate(
            "retry me",
            config=GenerateConfig(max_retries=2, timeout=30),
        )

    assert out.completion == "recovered"
    assert len(transport.requests) == 2


async def test_interactions_gemini_vs_vertex_safety_settings_wire_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini Developer API filters Vertex-only harm categories and maps block_none -> off."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    gemini_transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", text="ok"))]
    )
    _patch_default_async_client(monkeypatch, gemini_transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        await model.generate("hello")

    assert len(gemini_transport.bodies) == 1
    body = gemini_transport.bodies[0]
    assert body is not None
    safety = body.get("safety_settings")
    assert isinstance(safety, list) and len(safety) > 0
    categories = {item["type"] for item in safety}
    thresholds = {item["threshold"] for item in safety}
    assert "civic_integrity" not in categories
    assert not any(c.startswith("image_") for c in categories)
    assert "block_none" not in thresholds
    assert thresholds == {"off"}


async def test_interactions_stateless_zero_id_leakage_vs_stateful_chaining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stateless mode sends store=False and never chains; stateful mode chains IDs."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    from inspect_ai.model import ChatMessageTool, ChatMessageUser

    # Stateless multi-turn replay: server returns empty id ("") -> normalized to None,
    # and even if history has a response_id, store=False never sends previous_interaction_id.
    stateless_transport = _StubTransport(
        [
            _json_response(
                _make_interaction(
                    interaction_id="",
                    status="requires_action",
                    steps=[
                        {
                            "type": "function_call",
                            "id": "call_stateless",
                            "name": "ping",
                            "arguments": {"x": 1},
                        }
                    ],
                )
            ),
            _json_response(_make_interaction(interaction_id="", text="done")),
        ]
    )
    _patch_default_async_client(monkeypatch, stateless_transport)
    ping_tool = ToolInfo(
        name="ping",
        description="Ping",
        parameters=ToolParams(properties={"x": ToolParam(type="integer")}),
    )

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out1 = await model.generate("run ping", tools=[ping_tool])
        assert out1.response_id is None
        out2 = await model.generate(
            [
                ChatMessageUser(content="run ping"),
                out1.message,
                ChatMessageTool(
                    content="pong", tool_call_id="call_stateless", function="ping"
                ),
            ],
            tools=[ping_tool],
        )
        assert out2.response_id is None
        assert out2.completion == "done"

    assert stateless_transport.bodies[0] is not None
    assert stateless_transport.bodies[1] is not None
    assert stateless_transport.bodies[0]["store"] is False
    assert "previous_interaction_id" not in stateless_transport.bodies[0]
    assert stateless_transport.bodies[1]["store"] is False
    assert "previous_interaction_id" not in stateless_transport.bodies[1]

    # Stateful mode: store=True, preserves response_id, chains previous_interaction_id
    stateful_transport = _StubTransport(
        [
            _json_response(
                _make_interaction(interaction_id="int_chain_1", text="turn 1")
            ),
            _json_response(
                _make_interaction(interaction_id="int_chain_2", text="turn 2")
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, stateful_transport)

    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        interactions_store=True,
        memoize=False,
    ) as model:
        s1 = await model.generate("first")
        assert s1.response_id == "int_chain_1"
        s2 = await model.generate(
            [
                ChatMessageUser(content="first"),
                s1.message,
                ChatMessageUser(content="second"),
            ]
        )
        assert s2.response_id == "int_chain_2"

    assert stateful_transport.bodies[0] is not None
    assert stateful_transport.bodies[1] is not None
    assert stateful_transport.bodies[0]["store"] is True
    assert stateful_transport.bodies[1]["store"] is True
    assert stateful_transport.bodies[1]["previous_interaction_id"] == "int_chain_1"


async def test_interactions_vertex_multimodal_inline_pdf_and_tool_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vertex AI Interactions sends inline PDF and tool-result image natively without Files API."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-proj")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setenv("VERTEX_API_KEY", "vertex-express-key")

    from inspect_ai._util.content import ContentDocument, ContentImage, ContentText
    from inspect_ai.model import ChatMessageAssistant, ChatMessageTool, ChatMessageUser

    tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
    tiny_pdf_b64 = "JVBERi0xLjQK"  # "%PDF-1.4\n"

    transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", text="seen both"))]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/vertex/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate(
            [
                ChatMessageUser(
                    content=[
                        ContentText(text="Inspect PDF and screenshot"),
                        ContentDocument(
                            document=f"data:application/pdf;base64,{tiny_pdf_b64}",
                            mime_type="application/pdf",
                        ),
                    ]
                ),
                ChatMessageAssistant(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call_shot",
                            function="screenshot",
                            arguments={},
                        )
                    ],
                ),
                ChatMessageTool(
                    content=[
                        ContentText(text="Rendered view"),
                        ContentImage(image=f"data:image/png;base64,{tiny_png_b64}"),
                    ],
                    tool_call_id="call_shot",
                    function="screenshot",
                ),
            ]
        )

    assert out.completion == "seen both"
    assert len(transport.requests) == 1
    assert "aiplatform.googleapis.com/v1beta1/" in str(transport.requests[0].url)
    assert str(transport.requests[0].url).endswith("/interactions")
    body = transport.bodies[0]
    assert body is not None
    steps = body["input"]
    user_step = steps[0]
    assert any(c.get("type") == "document" for c in user_step["content"])
    result_steps = [s for s in steps if s.get("type") == "function_result"]
    assert len(result_steps) == 1
    result_items = result_steps[0]["result"]
    assert isinstance(result_items, list)
    assert any(item.get("type") == "image" for item in result_items)


# ---------------------------------------------------------------------------
# Live Gemini Developer API & Vertex AI Parity Tests (opt-in)
# ---------------------------------------------------------------------------


@skip_if_no_google
@pytest.mark.parametrize("model_id", ["gemini-4-hydrogen"])
async def test_live_gemini_interactions_parity(model_id: str) -> None:
    prompt = "Compute 19 * 23 and reply with only the integer."
    async with get_model(
        f"google/{model_id}", interactions_api=False, memoize=False
    ) as gc_model:
        gc_out = await gc_model.generate(
            prompt, config=GenerateConfig(reasoning_effort="low")
        )
    async with get_model(
        f"google/{model_id}", interactions_api=True, memoize=False
    ) as iapi_model:
        iapi_out = await iapi_model.generate(
            prompt, config=GenerateConfig(reasoning_effort="low")
        )

    assert "437" in gc_out.completion
    assert "437" in iapi_out.completion
    assert iapi_out.stop_reason == "stop"
    assert iapi_out.usage is not None
    assert iapi_out.usage.input_tokens > 0
    assert iapi_out.usage.output_tokens > 0
    assert iapi_out.metadata is not None
    assert iapi_out.metadata.get("status") == "completed"


@skip_if_no_vertex
async def test_live_vertex_interactions_parity() -> None:
    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
    if location not in ("global", "us", "eu"):
        pytest.skip(f"Vertex Interactions requires global/us/eu (got {location})")

    prompt = "Compute 17 * 29 and reply with only the integer."
    async with get_model(
        "google/vertex/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as iapi_model:
        out = await iapi_model.generate(
            prompt, config=GenerateConfig(reasoning_effort="low")
        )

    assert "493" in out.completion
    assert out.stop_reason == "stop"
    assert out.usage is not None
    assert out.usage.input_tokens > 0
    assert out.metadata is not None
    assert out.metadata.get("status") == "completed"


@skip_if_no_google
def test_live_gemini_interactions_eval_tool_loop() -> None:
    @tool
    def multiply() -> Any:
        async def execute(a: int, b: int) -> str:
            """Multiply two integers.

            Args:
                a: First integer.
                b: Second integer.
            """
            return str(a * b)

        return execute

    from inspect_ai.scorer import includes
    from inspect_ai.solver import generate, use_tools

    log = eval(
        Task(
            dataset=[
                Sample(
                    input="Use the multiply tool to compute 14 * 17 and state the result.",
                    target="238",
                )
            ],
            solver=[use_tools([multiply()]), generate()],
            scorer=includes(),
        ),
        model=get_model(
            "google/gemini-4-hydrogen",
            interactions_api=True,
            config=GenerateConfig(reasoning_effort="low"),
            memoize=False,
        ),
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    assert len(log.samples) == 1
    assert log.samples[0].score is not None
    assert log.samples[0].score.value == "C"
