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

    # Empty/whitespace service_tier rejected; unrecognized future tier passes through
    with pytest.raises(ValueError, match="service_tier"):
        GoogleGenAIAPI(
            "gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=True,
            service_tier="   ",
        )
    future_tier_api = GoogleGenAIAPI(
        "gemini-4-hydrogen",
        None,
        None,
        cfg,
        interactions_api=True,
        service_tier="Future-Tier",
    )
    assert future_tier_api.service_tier == "future-tier"


def test_vertex_locations_pass_through_to_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-proj")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    cfg = GenerateConfig()

    # Neither GenerateContent nor Interactions blocks Vertex locations client-side
    for flag in (None, False, True):
        api = GoogleGenAIAPI(
            "vertex/gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=flag,
        )
        assert api.is_vertex() is True

    for loc in ("global", "us", "eu", "europe-west4"):
        api = GoogleGenAIAPI(
            "vertex/gemini-4-hydrogen",
            None,
            None,
            cfg,
            interactions_api=True,
            location=loc,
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
    thought_blocks = [
        c
        for c in reasoning_blocks
        if isinstance(c.internal, dict)
        and c.internal.get("google_interactions_thought")
    ]
    anchor_blocks = [
        c
        for c in reasoning_blocks
        if isinstance(c.internal, dict) and "gemini_function_call_id" in c.internal
    ]
    assert len(thought_blocks) == 1
    assert thought_blocks[0].signature == "sig_stream"
    assert len(anchor_blocks) == 1
    assert isinstance(anchor_blocks[0].internal, dict)
    assert anchor_blocks[0].internal["gemini_function"] == "lookup"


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
    assert categories == {
        "dangerous_content",
        "harassment",
        "hate_speech",
        "sexually_explicit",
    }
    assert thresholds == {"off"}

    # Explicit caller safety_settings (including block_none, civic_integrity, image_*) pass verbatim without rewriting
    override_transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", text="ok"))]
    )
    _patch_default_async_client(monkeypatch, override_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        safety_settings={
            "hate_speech": "none",
            "civic_integrity": "none",
            "image_hate": "only_high",
            "jailbreak": "medium_and_above",
        },
        memoize=False,
    ) as model:
        await model.generate("hello")

    override_body = override_transport.bodies[0]
    assert override_body is not None
    by_type = {s["type"]: s["threshold"] for s in override_body["safety_settings"]}
    assert by_type["hate_speech"] == "block_none"
    assert by_type["civic_integrity"] == "block_none"
    assert by_type["image_hate"] == "block_only_high"
    assert by_type["jailbreak"] == "block_medium_and_above"
    assert by_type["harassment"] == "off"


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
    monkeypatch.delenv("VERTEX_API_KEY", raising=False)

    from unittest.mock import MagicMock

    fake_creds = MagicMock()
    fake_creds.valid = True
    fake_creds.expired = False
    fake_creds.token = "test-vertex-adc-token"
    fake_creds.quota_project_id = None
    monkeypatch.setattr(
        "google.auth.default",
        lambda scopes=None: (fake_creds, "test-proj"),
    )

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


async def test_audit_regressions_client_close_sse_refusal_agent_and_extra_body(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify socket cleanup, SSE refusal/overflow, agent oneof, and extra_body merge."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    # 1. Per-call httpx.AsyncClient is always closed on both success and failure
    created_clients: list[httpx.AsyncClient] = []

    def _tracking_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        c = httpx.AsyncClient(
            transport=_StubTransport(
                [_json_response(_make_interaction(interaction_id="", text="ok"))]
            ),
            timeout=kwargs.get("timeout", 30.0),
        )
        created_clients.append(c)
        return c

    monkeypatch.setattr(
        "inspect_ai.model._providers.google.default_async_client", _tracking_client
    )
    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate("ping")
        assert out.completion == "ok"
    assert len(created_clients) == 1
    assert created_clients[0].is_closed is True

    # 2. SSE error event with blocked code returns content_filter (not exception) with error=None
    sse_transport = _StubTransport(
        [
            _sse_response(
                [
                    {
                        "event_type": "interaction.created",
                        "interaction": {"id": "", "model": "gemini-4-hydrogen"},
                    },
                    {
                        "event_type": "error",
                        "error": {
                            "code": "content_blocked",
                            "message": "Input blocked by policy.",
                        },
                    },
                ]
            ),
            _sse_response(
                [
                    {
                        "event_type": "interaction.created",
                        "interaction": {"id": "", "model": "gemini-4-hydrogen"},
                    },
                    {
                        "event_type": "step.start",
                        "index": 0,
                        "step": {"type": "function_call", "id": "c_bad", "name": "fn"},
                    },
                    {
                        "event_type": "step.delta",
                        "index": 0,
                        "delta": {
                            "type": "arguments_delta",
                            "arguments": "{not valid json",
                        },
                    },
                    {"event_type": "step.stop", "index": 0},
                    {
                        "event_type": "interaction.completed",
                        "interaction": {
                            "id": "",
                            "model": "gemini-4-hydrogen",
                            "status": "requires_action",
                            "usage": {
                                "total_input_tokens": 10,
                                "total_output_tokens": 5,
                                "total_tokens": 15,
                            },
                        },
                    },
                ]
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, sse_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        streaming=True,
        memoize=False,
    ) as model:
        blocked = await model.generate("blocked prompt")
        assert blocked.stop_reason == "content_filter"
        assert blocked.error is None
        assert blocked.choices[0].stop_details is not None
        assert blocked.choices[0].stop_details.type == "content_blocked"

        bad_tool = await model.generate(
            "call fn",
            tools=[ToolInfo(name="fn", description="fn", parameters=ToolParams())],
        )
        assert bad_tool.message.tool_calls is not None
        assert bad_tool.message.tool_calls[0].parse_error is not None

    # 3. Agent extra_body omits model & store=False; cached_content & speech_config merge cleanly
    misc_transport = _StubTransport(
        [
            _json_response(
                _make_interaction(interaction_id="ag_1", text="research done")
            ),
            _json_response(_make_interaction(interaction_id="", text="spoken")),
        ]
    )
    _patch_default_async_client(monkeypatch, misc_transport)
    async with get_model("google/gemini-4-hydrogen", memoize=False) as model:
        ag_out = await model.generate(
            "research topic",
            config=GenerateConfig(
                extra_body={"agent": "deep-research-pro-preview-12-2025"}
            ),
        )
        assert ag_out.completion == "research done"

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        with caplog.at_level("WARNING"):
            await model.generate(
                "say hi",
                config=GenerateConfig(
                    temperature=0.4,
                    extra_body={
                        "cached_content": "cachedContents/123",
                        "service_tier": None,
                        "stream": False,
                        "generation_config": {
                            "speech_config": [{"voice": "kore"}],
                            "temperature": 1.9,
                        },
                    },
                ),
            )

    agent_body = misc_transport.bodies[0]
    assert agent_body is not None
    assert agent_body["agent"] == "deep-research-pro-preview-12-2025"
    assert "model" not in agent_body
    assert "store" not in agent_body
    assert "generation_config" not in agent_body

    extra_req = misc_transport.bodies[1]
    assert extra_req is not None
    assert extra_req["cached_content"] == "cachedContents/123"
    assert "service_tier" not in extra_req
    assert extra_req["generation_config"]["temperature"] == 0.4
    assert extra_req["generation_config"]["speech_config"] == [{"voice": "kore"}]
    assert any("extra_body" in r.message for r in caplog.records)

    # 4. Auto-routing ignores store=False/background=False and internal_tools=False
    api_auto = GoogleGenAIAPI("gemini-4-hydrogen", None, None, GenerateConfig())
    assert not api_auto.uses_interactions_api(
        [], GenerateConfig(extra_body={"store": False, "background": False})
    )
    assert not api_auto.uses_interactions_api(
        [
            ToolInfo(
                name="url_context", description="u", options={"type": "url_context"}
            )
        ],
        GenerateConfig(internal_tools=False),
    )
    assert api_auto.uses_interactions_api(
        [
            ToolInfo(
                name="url_context", description="u", options={"type": "url_context"}
            )
        ],
        GenerateConfig(),
    )

    # 5. Canonical non-retryable error codes never retry even when message contains '500'/'timeout'
    from inspect_ai.model._providers.google_interactions import (
        _classify_interactions_error_code,
    )

    for code in (
        "invalid_request",
        "parameter_unknown",
        "model_not_found",
        "authentication",
    ):
        assert _classify_interactions_error_code(
            code, "max_output_tokens 500 timeout internal error"
        ) == (False, False)
    assert _classify_interactions_error_code("quota_exceeded", "quota hit") == (
        True,
        True,
    )
    assert _classify_interactions_error_code("api_error", "backend fault") == (
        True,
        False,
    )
    assert _classify_interactions_error_code("malformed_function_call", "bad call") == (
        True,
        False,
    )


async def test_background_poll_retries_429_and_cancels_on_fatal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    cancel_called: list[str] = []

    def _handle_429(_req: httpx.Request) -> httpx.Response:
        return _json_response(
            {"error": {"code": "rate_limit_exceeded", "message": "Slow down"}},
            status_code=429,
            headers={"retry-after": "0"},
        )

    # First run: transient 429 on GET recovers without re-POSTing create
    recover_transport = _StubTransport(
        [
            _json_response(
                {"id": "bg_ok", "status": "in_progress", "model": "gemini-4-hydrogen"}
            ),
            _handle_429,
            _json_response(_make_interaction(interaction_id="bg_ok", text="completed")),
        ]
    )
    _patch_default_async_client(monkeypatch, recover_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        background=True,
        memoize=False,
    ) as model:
        res = await model.generate("run bg")
        assert res.completion == "completed"
    assert [r.method for r in recover_transport.requests] == ["POST", "GET", "GET"]

    # Second run: fatal 403 on GET triggers best-effort POST .../cancel
    def _record_cancel(req: httpx.Request) -> httpx.Response:
        cancel_called.append(str(req.url))
        return _json_response({"id": "bg_fail", "status": "cancelled"})

    fail_transport = _StubTransport(
        [
            _json_response(
                {"id": "bg_fail", "status": "in_progress", "model": "gemini-4-hydrogen"}
            ),
            _json_response(
                {"error": {"code": "permission_denied", "message": "Denied"}},
                status_code=403,
            ),
            _record_cancel,
        ]
    )
    _patch_default_async_client(monkeypatch, fail_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        background=True,
        memoize=False,
    ) as model:
        with pytest.raises(Exception):
            await model.generate("run bg fail")
    assert len(cancel_called) == 1
    assert cancel_called[0].endswith("/bg_fail/cancel")


async def test_interactions_oauth_never_sends_placeholder_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """use_adc=True injects Bearer token + quota project and strips x-goog-api-key."""
    from unittest.mock import MagicMock

    from inspect_ai.model._providers.util import OAUTH_PLACEHOLDER_API_KEY

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    fake_creds = MagicMock()
    fake_creds.token = "test-oauth-bearer-token"
    fake_creds.valid = True

    async def _noop_ensure() -> None:
        return None

    fake_creds.ensure_valid = _noop_ensure
    fake_creds.headers.return_value = {
        "Authorization": "Bearer test-oauth-bearer-token",
        "x-goog-user-project": "my-quota-proj",
    }
    monkeypatch.setattr(
        "inspect_ai.model._providers.google.resolve_google_credentials",
        lambda _scopes: fake_creds,
    )

    oauth_transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", text="authed"))]
    )
    _patch_default_async_client(monkeypatch, oauth_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        use_adc=True,
        quota_project_id="my-quota-proj",
        memoize=False,
    ) as model:
        res = await model.generate("hi")
        assert res.completion == "authed"

    sent_headers = {
        k.lower(): v for k, v in oauth_transport.requests[0].headers.items()
    }
    assert "x-goog-api-key" not in sent_headers
    assert OAUTH_PLACEHOLDER_API_KEY not in str(sent_headers)
    assert sent_headers["authorization"] == "Bearer test-oauth-bearer-token"
    assert sent_headers["x-goog-user-project"] == "my-quota-proj"


async def test_deferred_stream_checkpoint_resume_and_cross_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify deferred auto-streaming, checkpoint resume, zero-arg events, and cross-replay."""
    from inspect_ai._util.content import ContentToolUse
    from inspect_ai.model import ChatMessageUser
    from inspect_ai.model._providers.google import parts_from_server_tool_use
    from inspect_ai.model._providers.google_interactions import (
        GoogleInteractionsError,
        _InteractionsStreamAccumulator,
    )
    from inspect_ai.model._stream import StreamToolCallEvent

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    # 1. service_tier="deferred" suppresses implicit on_stream auto-streaming
    deferred_transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", text="deferred ok"))]
    )
    _patch_default_async_client(monkeypatch, deferred_transport)

    async def _noop_stream(_e: Any) -> None:
        return None

    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        service_tier="deferred",
        memoize=False,
    ) as model:
        out = await model.generate("batch me", on_stream=_noop_stream)
        assert out.completion == "deferred ok"
    assert deferred_transport.bodies[0] is not None
    assert deferred_transport.bodies[0]["service_tier"] == "deferred"
    assert "stream" not in deferred_transport.bodies[0]

    # 2. Uncheckpointed stream drop clears uncommitted hop state (no continuation_token)
    acc = _InteractionsStreamAccumulator()
    await acc.process_event(
        {
            "event_type": "interaction.created",
            "interaction": {"id": "hop_a", "model": "gemini-4-hydrogen"},
        }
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
            "delta": {"type": "text", "text": "STALE_PARTIAL"},
        }
    )
    # Reconnect emits a new interaction.created without interaction.completed
    await acc.process_event(
        {
            "event_type": "interaction.created",
            "interaction": {"id": "hop_b", "model": "gemini-4-hydrogen"},
        }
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
            "delta": {"type": "text", "text": "CLEAN_FINAL"},
        }
    )
    await acc.process_event({"event_type": "step.stop", "index": 0})
    await acc.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "hop_b",
                "model": "gemini-4-hydrogen",
                "status": "completed",
            },
        }
    )
    final = acc.finalize_on_eof()
    assert final is not None
    assert "STALE_PARTIAL" not in json.dumps(final)
    assert final["steps"][0]["content"][0]["text"] == "CLEAN_FINAL"

    # 3. Terminal status_update(failed) without interaction.completed surfaces exact error
    acc_fail = _InteractionsStreamAccumulator()
    await acc_fail.process_event(
        {
            "event_type": "interaction.status_update",
            "interaction_id": "i_dead",
            "status": "failed",
            "error": {"code": "invalid_request", "message": "Bad tool schema"},
        }
    )
    with pytest.raises(GoogleInteractionsError, match="Bad tool schema") as exc_info:
        acc_fail.finalize_on_eof()
    assert exc_info.value.retryable is False

    # 4. Zero-arg streamed function_call emits StreamToolCallEvent on step.stop
    seen_events: list[Any] = []
    zero_transport = _StubTransport(
        [
            _sse_response(
                [
                    {
                        "event_type": "interaction.created",
                        "interaction": {"id": "", "model": "gemini-4-hydrogen"},
                    },
                    {
                        "event_type": "step.start",
                        "index": 0,
                        "step": {
                            "type": "function_call",
                            "id": "call_z",
                            "name": "list_files",
                        },
                    },
                    {"event_type": "step.stop", "index": 0},
                    {
                        "event_type": "interaction.completed",
                        "interaction": {
                            "id": "",
                            "model": "gemini-4-hydrogen",
                            "status": "requires_action",
                        },
                    },
                ]
            )
        ]
    )
    _patch_default_async_client(monkeypatch, zero_transport)

    async def _collect_stream(ev: Any) -> None:
        seen_events.append(ev)

    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        streaming=True,
        memoize=False,
    ) as model:
        await model.generate(
            [ChatMessageUser(content="list")],
            tools=[
                ToolInfo(name="list_files", description="ls", parameters=ToolParams())
            ],
            on_stream=_collect_stream,
        )
    assert any(
        isinstance(e, StreamToolCallEvent) and e.function == "list_files"
        for e in seen_events
    )

    # 5. Cross-replay: Interactions code_execution ContentToolUse converts cleanly to GC Parts
    tu = ContentToolUse(
        tool_type="code_execution",
        id="ce_1",
        name="code_execution",
        arguments='{"language": "python", "code": "print(1)"}',
        result="1\n",
        internal={
            "interactions_steps": [
                {
                    "type": "code_execution_call",
                    "id": "ce_1",
                    "arguments": {"language": "python", "code": "print(1)"},
                },
                {
                    "type": "code_execution_result",
                    "call_id": "ce_1",
                    "result": "1\n",
                    "is_error": False,
                },
            ]
        },
    )
    gc_parts = parts_from_server_tool_use(tu)
    assert len(gc_parts) == 2
    assert gc_parts[0].executable_code is not None
    assert gc_parts[0].executable_code.code == "print(1)"
    assert gc_parts[1].code_execution_result is not None
    assert gc_parts[1].code_execution_result.output == "1\n"


@pytest.mark.anyio
async def test_non_retryable_exception_breaks_gaos_permanent_error_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-retryable transport exceptions unwrap _gaos PermanentError cycles."""
    from inspect_ai._util.rich import format_traceback

    async def _fail_handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom in custom transport")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_fail_handler)
    ) as client:
        monkeypatch.setattr(
            "inspect_ai.model._providers.google.default_async_client",
            lambda **_: client,
        )
        model = get_model(
            "google/gemini-4-hydrogen",
            api_key="test-key",
            interactions_api=True,
        )
        with pytest.raises(RuntimeError, match="boom in custom transport") as exc_info:
            await model.generate("hi")

    ex = exc_info.value
    assert ex.__context__ is None
    tb_text, _ = format_traceback(type(ex), ex, ex.__traceback__)
    assert "boom in custom transport" in tb_text


@pytest.mark.anyio
async def test_mid_hop_sse_checkpoint_resume_preserves_steps_signatures_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-hop checkpoint reconnect keeps pre-checkpoint text, thought signature, and usage."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    captured_bodies: list[dict[str, Any]] = []
    attempt = 0

    class _DroppingLegStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            events: list[dict[str, Any]] = [
                {
                    "event_type": "interaction.created",
                    "interaction": {
                        "id": "int_ckpt_1",
                        "model": "gemini-4-hydrogen",
                        "status": "in_progress",
                    },
                },
                {
                    "event_type": "step.start",
                    "index": 0,
                    "step": {"type": "thought"},
                },
                {
                    "event_type": "step.delta",
                    "index": 0,
                    "delta": {"type": "thought_signature", "signature": "sig_leg1"},
                },
                {"event_type": "step.stop", "index": 0},
                {
                    "event_type": "step.start",
                    "index": 1,
                    "step": {"type": "model_output", "content": []},
                },
                {
                    "event_type": "step.delta",
                    "index": 1,
                    "delta": {"type": "text", "text": "Part A "},
                },
                {"event_type": "step.stop", "index": 1},
                {
                    "event_type": "interaction.status_update",
                    "interaction_id": "int_ckpt_1",
                    "status": "in_progress",
                    "continuation_token": "ckpt_tok_1",
                    "usage": {
                        "total_input_tokens": 100,
                        "total_output_tokens": 2,
                        "total_thought_tokens": 5,
                        "total_tokens": 107,
                    },
                },
            ]
            for ev in events:
                yield f"event: {ev['event_type']}\ndata: {json.dumps(ev)}\n\n".encode()
            raise httpx.RemoteProtocolError("mid-hop disconnect after checkpoint")

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        captured_bodies.append(json.loads(request.content.decode()))
        if attempt == 1:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_DroppingLegStream(),
                request=request,
            )
        return _sse_response(
            [
                {
                    "event_type": "interaction.created",
                    "interaction": {
                        "id": "int_ckpt_2",
                        "model": "gemini-4-hydrogen",
                        "status": "in_progress",
                    },
                },
                {
                    "event_type": "step.start",
                    "index": 0,
                    "step": {"type": "model_output", "content": []},
                },
                {
                    "event_type": "step.delta",
                    "index": 0,
                    "delta": {"type": "text", "text": "Part B"},
                },
                {"event_type": "step.stop", "index": 0},
                {
                    "event_type": "interaction.completed",
                    "interaction": {
                        "id": "int_ckpt_2",
                        "model": "gemini-4-hydrogen",
                        "status": "completed",
                        "usage": {
                            "total_input_tokens": 102,
                            "total_output_tokens": 2,
                            "total_thought_tokens": 3,
                            "total_tokens": 107,
                        },
                    },
                },
            ]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        monkeypatch.setattr(
            "inspect_ai.model._providers.google.default_async_client",
            lambda **_: client,
        )
        async with get_model(
            "google/gemini-4-hydrogen",
            interactions_api=True,
            streaming=True,
            memoize=False,
        ) as model:
            out = await model.generate("Stream across checkpoint")

    assert attempt == 2
    assert captured_bodies[1].get("continuation_token") == "ckpt_tok_1"
    assert out.completion == "Part A Part B"
    assert out.input_context_tokens == 100
    assert out.usage is not None
    assert out.usage.output_tokens == 12  # (2 + 5) + (2 + 3)
    assert out.usage.reasoning_tokens == 8  # 5 + 3
    assert isinstance(out.message.content, list)
    sigs = [
        c.signature
        for c in out.message.content
        if isinstance(c, ContentReasoning) and c.signature
    ]
    assert sigs == ["sig_leg1"]


@pytest.mark.anyio
async def test_agent_mode_options_static_autoroute_and_max_token_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify agent response_format/safety/stream, invalid agent, static autoroute, and 400 max_tokens."""
    from inspect_ai.model import ResponseSchema
    from inspect_ai.util._json import JSONSchema

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    # 1. Agent mode forwards response_format, explicit safety_settings, and explicit background streaming
    sse_events = [
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "int_agent_1",
                "status": "completed",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": '{"ok": true}'}],
                    }
                ],
            },
        }
    ]
    transport = _StubTransport(
        [
            _sse_response(sse_events),
            _json_response(
                {
                    "error": {
                        "code": "agent_max_token_limit",
                        "message": "Agent reached max token budget.",
                    }
                },
                status_code=400,
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    schema = ResponseSchema(
        name="res",
        json_schema=JSONSchema(
            type="object", properties={"ok": JSONSchema(type="boolean")}
        ),
    )
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        background=True,
        streaming=True,
        safety_settings={"harassment": "block_only_high"},
        memoize=False,
    ) as model:
        out = await model.generate(
            "Research",
            config=GenerateConfig(
                extra_body={"agent": "deep-research-pro-preview-12-2025"},
                response_schema=schema,
            ),
        )
        assert out.completion == '{"ok": true}'
        max_out = await model.generate(
            "Over budget",
            config=GenerateConfig(
                extra_body={"agent": "deep-research-pro-preview-12-2025"}
            ),
        )
        assert max_out.stop_reason == "max_tokens"

        # Invalid non-string or blank extra_body.agent raises ValueError
        for bad_agent in (123, "   "):
            with pytest.raises(ValueError, match="extra_body.agent"):
                await model.generate(
                    "Bad", config=GenerateConfig(extra_body={"agent": bad_agent})
                )

    body = transport.bodies[0]
    assert body is not None
    assert body["agent"] == "deep-research-pro-preview-12-2025"
    assert "model" not in body
    assert body["background"] is True
    assert body["stream"] is True
    assert "response_format" in body
    assert body["safety_settings"] == [
        {"type": "harassment", "threshold": "block_only_high"}
    ]

    # 2. Static auto-routed Interactions instances advertise tool_result_documents & tools_required
    auto_model = get_model(
        "google/gemini-4-hydrogen",
        interactions_store=True,
        memoize=False,
    )
    assert auto_model.api.tool_result_documents() is True
    assert auto_model.api.tools_required() is True
