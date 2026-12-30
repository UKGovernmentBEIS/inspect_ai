"""Unit, integration, and live tests for Google Interactions API."""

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
from test_helpers.utils import skip_if_no_google, skip_if_no_vertex, skip_if_trio

from inspect_ai import Task, eval
from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    GenerateConfig,
    StreamEvent,
    StreamReasoningEvent,
    StreamToolCallEvent,
    get_model,
)
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._providers._google_interactions_common import (
    GoogleInteractionsError,
    classify_interactions_error_code,
)
from inspect_ai.model._providers._google_interactions_stream import (
    InteractionsStreamAccumulator,
)
from inspect_ai.model._providers.google import GoogleGenAIAPI
from inspect_ai.model._providers.google_interactions import (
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
    assert api_default.supports_remote_mcp() is False
    assert api_default.supports_xhigh_thinking() is True
    assert api_default.tool_result_documents() is False
    assert api_default.tools_required() is False

    api_true = GoogleGenAIAPI(
        "gemini-4-hydrogen", None, None, cfg, interactions_api=True
    )
    assert api_true.uses_interactions_api([], cfg) is True
    assert api_true.supports_remote_mcp() is True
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
    assert api_false.supports_remote_mcp() is False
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
    assert api_auto_store.supports_remote_mcp() is False

    api_auto_bg = GoogleGenAIAPI("gemini-4-hydrogen", None, None, cfg, background=True)
    assert api_auto_bg.uses_interactions_api([], cfg) is True
    assert api_auto_bg.supports_remote_mcp() is False

    # Remote MCP requires explicit interactions_api=True and does not auto-route.
    from inspect_ai.tool._mcp._config import MCPServerConfigHTTP
    from inspect_ai.tool._mcp._remote import mcp_server_tool
    from inspect_ai.tool._tool_def import ToolDef

    mcp_def = ToolDef(
        mcp_server_tool(
            MCPServerConfigHTTP(
                type="http",
                name="docs",
                url="https://mcp.example.com",
            )
        )
    )
    mcp_info = ToolInfo(
        name=mcp_def.name,
        description=mcp_def.description,
        parameters=mcp_def.parameters,
        options=mcp_def.options,
    )
    assert api_default.uses_interactions_api([mcp_info], cfg) is False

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
# End-to-End Mocked Transport Integration Tests (asyncio)
# ---------------------------------------------------------------------------


def test_interactions_and_vertex_rejected_under_trio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactions and Vertex raise PrerequisiteError under Trio; Gemini API stays allowed."""
    from types import SimpleNamespace
    from typing import cast

    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_USE_ADC", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")

    # Constructed synchronously outside an event loop (as `eval()` can do).
    pre_iapi = get_model(
        "google/gemini-4-hydrogen",
        api_key="test-key",
        interactions_api=True,
        memoize=False,
    )
    pre_vertex = get_model(
        "google/vertex/gemini-4-hydrogen",
        project="test-proj",
        location="global",
        memoize=False,
    )
    iapi_msg = "Gemini Interactions API does not work with the trio async backend"
    vertex_msg = "Google Vertex AI provider does not work with the trio async backend"

    async def _run() -> None:
        with pytest.raises(PrerequisiteError, match=iapi_msg):
            get_model(
                "google/gemini-4-hydrogen",
                api_key="test-key",
                interactions_api=True,
                memoize=False,
            )
        with pytest.raises(PrerequisiteError, match=iapi_msg):
            get_model(
                "google/gemini-4-hydrogen",
                api_key="test-key",
                interactions_store=True,
                memoize=False,
            )
        with pytest.raises(PrerequisiteError, match=vertex_msg):
            get_model(
                "google/vertex/gemini-4-hydrogen",
                project="test-proj",
                location="global",
                memoize=False,
            )

        async with pre_iapi, pre_vertex:
            with pytest.raises(PrerequisiteError, match=iapi_msg):
                cast(GoogleGenAIAPI, pre_iapi.api).proxy_endpoint()
            with pytest.raises(PrerequisiteError, match=iapi_msg):
                await pre_iapi.generate("hi")
            with pytest.raises(PrerequisiteError, match=iapi_msg):
                await pre_iapi.count_tokens("hi")
            with pytest.raises(PrerequisiteError, match=vertex_msg):
                cast(GoogleGenAIAPI, pre_vertex.api).proxy_endpoint()
            with pytest.raises(PrerequisiteError, match=vertex_msg):
                await pre_vertex.generate("hi")
            with pytest.raises(PrerequisiteError, match=vertex_msg):
                await pre_vertex.count_tokens("hi")

        with pytest.raises(PrerequisiteError, match=iapi_msg):
            await generate_interactions(
                client=cast(Any, SimpleNamespace()),
                http_hooks=HttpHooks(),
                model_name="gemini-4-hydrogen",
                input=[],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                model_info=cast(GoogleGenAIAPI, pre_iapi.api),
                interactions_store=False,
                background=False,
                service_tier=None,
                streaming=False,
            )

        # Gemini Developer API with an API key still works under Trio, while
        # per-request auto-routing to Interactions fails with PrerequisiteError.
        async with get_model(
            "google/gemini-4-hydrogen", api_key="test-key", memoize=False
        ) as gc_model:
            gc_api = cast(GoogleGenAIAPI, gc_model.api)
            async with gc_api._managed_client() as client:
                assert client is not None
            with pytest.raises(PrerequisiteError, match=iapi_msg):
                await gc_model.generate(
                    "hi", config=GenerateConfig(extra_body={"background": True})
                )

        monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
        with pytest.raises(PrerequisiteError, match=vertex_msg):
            get_model(
                "google/gemini-4-hydrogen",
                project="test-proj",
                location="global",
                memoize=False,
            )

    anyio.run(_run, backend="trio")


@skip_if_trio
async def test_interactions_gemini_unary(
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


def _stateless_hop(
    text: str, input_tokens: int, *, token: str | None = None, tool_tokens: int = 0
) -> httpx.Response:
    """A `store=False` unary hop, which the API returns without an id."""
    hop = _make_interaction(
        text=text,
        status="requires_continuation" if token else "completed",
        usage={
            "total_input_tokens": input_tokens,
            "total_output_tokens": 10,
            "total_tool_use_tokens": tool_tokens,
            "total_tokens": input_tokens + 10 + tool_tokens,
        },
    )
    del hop["id"]
    if token:
        hop["continuation_token"] = token
    return _json_response(hop)


@skip_if_trio
async def test_stateless_unary_continuation_merges_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    transport = _StubTransport(
        [
            _stateless_hop("8,9,1", 100, token="t1"),
            _stateless_hop("0,11,1", 110, token="t2"),
            _stateless_hop("2,13", 120),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate("Count from 8 to 13")

    assert len(transport.requests) == 3
    assert out.completion == "8,9,10,11,12,13"
    assert [c.text for c in out.message.content if isinstance(c, ContentText)] == [
        "8,9,10,11,12,13"
    ]
    assert out.input_context_tokens == 100
    assert out.usage is not None
    assert out.usage.input_tokens == 330
    assert out.usage.output_tokens == 30


@skip_if_trio
async def test_single_hop_unary_keeps_text_blocks_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    steps = [
        {"type": "model_output", "content": [{"type": "text", "text": text}]}
        for text in ("first", "second")
    ]
    transport = _StubTransport(
        [_json_response(_make_interaction(interaction_id="", steps=steps))]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate("Hi")

    assert [c.text for c in out.message.content if isinstance(c, ContentText)] == [
        "first",
        "second",
    ]


@skip_if_trio
async def test_stateless_unary_continuation_refusal_reports_first_hop_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool-use tokens summed across hops are not counted as input context."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    transport = _StubTransport(
        [
            _stateless_hop("a", 100, token="t1", tool_tokens=5),
            _stateless_hop("b", 110, token="t2", tool_tokens=5),
            _json_response(
                {"error": {"code": "safety", "message": "Blocked on hop 3"}}, 400
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)

    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        out = await model.generate("Hi")

    assert len(transport.requests) == 3
    assert out.stop_reason == "content_filter"
    assert out.input_context_tokens == 100
    assert out.usage is not None
    assert out.usage.output_tokens == 20


@skip_if_trio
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
    assert thought_blocks[0].reasoning == "sig_stream"
    assert thought_blocks[0].signature is None
    assert len(anchor_blocks) == 1
    assert anchor_blocks[0].reasoning == "sig_stream"
    assert anchor_blocks[0].signature is None
    assert isinstance(anchor_blocks[0].internal, dict)
    assert anchor_blocks[0].internal["gemini_function"] == "lookup"
    assert "google_interactions_thought_signature" not in anchor_blocks[0].internal


@skip_if_trio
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


@skip_if_trio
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


@skip_if_trio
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
    acc = InteractionsStreamAccumulator()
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


@skip_if_trio
async def test_interactions_sdk_retries_disabled_no_multiplication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactions client suppresses SDK retries so Inspect owns retry budgets."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", None, None, GenerateConfig(), interactions_api=True
    )
    async with api._managed_client(
        api._http_options(GenerateConfig()),
        for_interactions=True,
    ) as client:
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


@skip_if_trio
async def test_interactions_gemini_vs_vertex_safety_settings_wire_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Safety settings merge onto defaults and pass explicit overrides directly."""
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


@skip_if_trio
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


@pytest.mark.parametrize(
    ("tool_name", "arg_key", "edited_value"),
    [
        ("bash", "command", "command pwd"),
        ("python", "code", "print('edited')"),
    ],
)
@pytest.mark.parametrize("edit_command", [False, True])
@skip_if_trio
async def test_interactions_stateful_chain_with_viewer_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arg_key: str,
    edited_value: str,
    edit_command: bool,
) -> None:
    """Viewer-equipped tool calls (with thoughts) stay chained unless edited."""
    from inspect_ai.model import (
        ChatMessage,
        ChatMessageAssistant,
        ChatMessageTool,
        ChatMessageUser,
    )
    from inspect_ai.tool import bash, python

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    tools = [bash() if tool_name == "bash" else python()]
    responses: list[httpx.Response | Callable[[httpx.Request], httpx.Response]] = [
        _json_response(
            _make_interaction(
                interaction_id=f"int_{turn}",
                status="requires_action",
                steps=[
                    {
                        "type": "thought",
                        "signature": f"sig_{turn}",
                        "summary": [{"type": "text", "text": f"thinking {turn}"}],
                    },
                    {
                        "type": "function_call",
                        "id": f"call_{turn}",
                        "name": tool_name,
                        "arguments": {
                            arg_key: (
                                f"echo {turn}"
                                if tool_name == "bash"
                                else f"print({turn})"
                            )
                        },
                    },
                ],
            )
        )
        for turn in range(1, 6)
    ]
    responses.append(
        _json_response(_make_interaction(interaction_id="int_6", text="done"))
    )
    transport = _StubTransport(responses)
    _patch_default_async_client(monkeypatch, transport)

    messages: list[ChatMessage] = [ChatMessageUser(content="start")]
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_store=True,
        memoize=False,
    ) as model:
        for turn in range(1, 6):
            out = await model.generate(messages, tools=tools)
            calls = out.message.tool_calls
            assert calls and calls[0].view is not None
            messages.append(out.message)
            messages.append(
                ChatMessageTool(
                    content=f"out {turn}",
                    tool_call_id=calls[0].id,
                    function=tool_name,
                )
            )
        if edit_command:
            first_assistant = messages[1]
            assert isinstance(first_assistant, ChatMessageAssistant)
            assert first_assistant.tool_calls is not None
            first_assistant.tool_calls[0].arguments[arg_key] = edited_value
        await model.generate(messages, tools=tools)

    assert len(transport.bodies) == 6
    for idx in range(5):
        body = transport.bodies[idx]
        assert body is not None
        assert len(body["input"]) == 1
        if idx > 0:
            assert body.get("previous_interaction_id") == f"int_{idx}"

    last = transport.bodies[5]
    assert last is not None
    if edit_command:
        assert "previous_interaction_id" not in last
        assert len(last["input"]) == 16
        assert last["input"][2]["arguments"] == {arg_key: edited_value}
    else:
        assert last.get("previous_interaction_id") == "int_5"
        assert [step["type"] for step in last["input"]] == ["function_result"]


@skip_if_trio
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
@skip_if_trio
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


@skip_if_no_google
@skip_if_trio
async def test_live_gemini_interactions_thought_summary_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stateless replay succeeds after splitting a real signed thought summary."""
    import copy

    from inspect_ai._util.http_defaults import default_async_client
    from inspect_ai.model._chat_message import ChatMessageTool, ChatMessageUser
    from inspect_ai.model._providers import google as google_provider
    from inspect_ai.model._providers._google_interactions_output import (
        interactions_model_output,
    )

    multiply_info = ToolInfo(
        name="multiply",
        description="Multiply two integers.",
        parameters=ToolParams(
            properties={
                "a": ToolParam(type="integer", description="First integer."),
                "b": ToolParam(type="integer", description="Second integer."),
            },
            required=["a", "b"],
        ),
    )
    user_msg = ChatMessageUser(
        content=(
            "Think briefly through the steps to compute (19 * 23) + 11, "
            "then call the multiply tool for 19 and 23."
        )
    )
    # 1x1 transparent PNG used to confirm non-text summary items are dropped.
    tiny_png_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBASc4s2YAAAAASUVORK5CYII="
    )

    captured_requests: list[dict[str, Any]] = []
    captured_responses: list[dict[str, Any]] = []
    orig_default_async_client = default_async_client

    def _recording_client(**kwargs: Any) -> Any:
        client = orig_default_async_client(**kwargs)

        async def _on_request(request: Any) -> None:
            if request.method == "POST" and request.url.path.endswith("/interactions"):
                body = await request.aread()
                captured_requests.append(json.loads(body))

        async def _on_response(response: Any) -> None:
            if (
                response.request.method == "POST"
                and response.request.url.path.endswith("/interactions")
                and response.status_code == 200
            ):
                await response.aread()
                captured_responses.append(json.loads(response.text))

        client.event_hooks["request"].append(_on_request)
        client.event_hooks["response"].append(_on_response)
        return client

    monkeypatch.setattr(google_provider, "default_async_client", _recording_client)

    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        streaming=False,
        memoize=False,
    ) as model:
        turn1 = await model.generate(
            [user_msg],
            tools=[multiply_info],
            config=GenerateConfig(reasoning_effort="medium"),
        )
        assert turn1.message.tool_calls, "Expected a tool call on turn 1"
        assert captured_responses, "Expected a 200 Interactions response on turn 1"
        raw_response = copy.deepcopy(captured_responses[-1])
        steps = raw_response.get("steps")
        assert isinstance(steps, list)

        thought_step: dict[str, Any] | None = None
        original_text = ""
        words: list[str] = []
        for step in steps:
            if not (
                isinstance(step, dict)
                and step.get("type") == "thought"
                and isinstance(step.get("signature"), str)
                and step.get("signature")
            ):
                continue
            raw_summary = step.get("summary")
            if not isinstance(raw_summary, list):
                continue
            candidate_text = "\n".join(
                text
                for item in raw_summary
                if isinstance(item, dict)
                and item.get("type") == "text"
                and isinstance(text := item.get("text"), str)
                and text
            )
            candidate_words = candidate_text.split()
            if len(candidate_words) >= 3:
                thought_step = step
                original_text = candidate_text
                words = candidate_words
                break
        assert thought_step is not None, (
            "Expected a signed thought step with a multi-word summary on turn 1"
        )
        signature = thought_step["signature"]
        third = max(1, len(words) // 3)
        parts = [
            " ".join(words[:third]),
            " ".join(words[third : 2 * third]),
            " ".join(words[2 * third :]),
        ]
        merged_summary = "\n".join(parts)
        if merged_summary == original_text:
            parts = [" ".join(words[:2]), " ".join(words[2:])]
            merged_summary = "\n".join(parts)
        assert merged_summary != original_text

        # Split the real summary across multiple text items plus an image item,
        # then round-trip through Inspect's output converter and stateless replay.
        thought_step["summary"] = [
            {"type": "text", "text": parts[0]},
            {"type": "image", "mime_type": "image/png", "data": tiny_png_b64},
            *({"type": "text", "text": part} for part in parts[1:]),
        ]
        replayed = interactions_model_output(
            raw_response, "gemini-4-hydrogen", tools=[multiply_info]
        )
        assert isinstance(replayed.message.content, list)
        reasoning_blocks = [
            c
            for c in replayed.message.content
            if isinstance(c, ContentReasoning)
            and c.reasoning == signature
            and c.summary is not None
        ]
        assert len(reasoning_blocks) == 1
        assert reasoning_blocks[0].redacted is True
        assert reasoning_blocks[0].summary == merged_summary
        assert replayed.message.tool_calls

        tool_results = [
            ChatMessageTool(
                content=str(int(tc.arguments["a"]) * int(tc.arguments["b"])),
                tool_call_id=tc.id,
                function=tc.function,
            )
            for tc in replayed.message.tool_calls
        ]
        turn1_req_count = len(captured_requests)
        turn2 = await model.generate(
            [user_msg, replayed.message, *tool_results],
            tools=[multiply_info],
            config=GenerateConfig(reasoning_effort="low"),
        )

    turn2_reqs = [
        r for r in captured_requests[turn1_req_count:] if "continuation_token" not in r
    ]
    assert turn2_reqs, "Expected a turn 2 Interactions request"
    turn2_req = turn2_reqs[-1]
    assert turn2_req.get("store") is False
    assert "previous_interaction_id" not in turn2_req
    turn2_input = turn2_req.get("input")
    assert isinstance(turn2_input, list)
    replayed_thoughts = [
        s
        for s in turn2_input
        if isinstance(s, dict)
        and s.get("type") == "thought"
        and s.get("signature") == signature
    ]
    assert len(replayed_thoughts) == 1
    assert replayed_thoughts[0].get("summary") == [
        {"type": "text", "text": merged_summary}
    ]
    assert turn2.stop_reason == "stop"
    assert "448" in turn2.completion


@skip_if_no_vertex
@skip_if_trio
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
    assert any(
        m.role == "tool" and getattr(m, "function", None) == "multiply"
        for m in log.samples[0].messages
    )


@skip_if_trio
async def test_per_call_httpx_client_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-call httpx.AsyncClient created for Interactions is always closed."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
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


@skip_if_trio
async def test_sse_refusal_and_malformed_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE blocked error returns content_filter rejection; malformed JSON sets parse_error."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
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
        assert blocked._rejection is True
        assert blocked.choices[0].stop_details is not None
        assert blocked.choices[0].stop_details.type == "content_blocked"

        bad_tool = await model.generate(
            "call fn",
            tools=[ToolInfo(name="fn", description="fn", parameters=ToolParams())],
        )
        assert bad_tool.message.tool_calls is not None
        assert bad_tool.message.tool_calls[0].parse_error is not None


@skip_if_trio
async def test_agent_oneof_extra_body_merge_and_error_codes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify agent oneof, extra_body merge, auto-routing guards, and canonical codes."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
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

    api_auto = GoogleGenAIAPI("gemini-4-hydrogen", None, None, GenerateConfig())
    assert not api_auto.uses_interactions_api(
        [], GenerateConfig(extra_body={"store": False, "background": False})
    )
    url_tool = ToolInfo(
        name="url_context", description="u", options={"type": "url_context"}
    )
    assert not api_auto.uses_interactions_api(
        [url_tool], GenerateConfig(internal_tools=False)
    )
    assert api_auto.uses_interactions_api([url_tool], GenerateConfig())

    for code in (
        "invalid_request",
        "parameter_unknown",
        "model_not_found",
        "authentication",
    ):
        assert classify_interactions_error_code(
            code, "max_output_tokens 500 timeout internal error"
        ) == (False, False)
    assert classify_interactions_error_code("quota_exceeded", "quota hit") == (
        True,
        True,
    )
    assert classify_interactions_error_code("api_error", "backend fault") == (
        True,
        False,
    )
    assert classify_interactions_error_code("malformed_function_call", "bad call") == (
        True,
        False,
    )


@skip_if_trio
async def test_background_poll_retries_429_and_does_not_cancel_on_poll_error(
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

    # Non-cancellation poll failure must NOT destroy the running remote interaction.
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
    assert cancel_called == []


@skip_if_trio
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


@skip_if_trio
async def test_interactions_oauth_does_not_leak_bearer_on_cross_origin_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactions disables redirects by default and skips OAuth headers off-origin."""
    from unittest.mock import MagicMock

    from google.genai.types import HttpOptions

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

    api = GoogleGenAIAPI(
        "gemini-4-hydrogen",
        base_url=None,
        api_key=None,
        interactions_api=True,
        use_adc=True,
        quota_project_id="my-quota-proj",
    )

    # Default Interactions client does not follow redirects.
    async with api._managed_client(for_interactions=True) as default_client:
        assert default_client._api_client._async_httpx_client is not None
        assert default_client._api_client._async_httpx_client.follow_redirects is False

    # Even with a caller-supplied client that enables follow_redirects, the
    # request hook must not re-attach the bearer token on another origin.
    seen: list[tuple[str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        if request.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(
                307, headers={"location": "https://other.example.invalid/v1beta/next"}
            )
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=True
    ) as caller_httpx:
        opts = HttpOptions(httpx_async_client=caller_httpx)
        async with api._managed_client(opts, for_interactions=True):
            resp = await caller_httpx.post(
                "https://generativelanguage.googleapis.com/v1beta/interactions"
            )
            assert resp.status_code == 200

    assert seen == [
        (
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            "Bearer test-oauth-bearer-token",
        ),
        ("https://other.example.invalid/v1beta/next", None),
    ]


def test_interactions_chain_scope_uses_provider_and_env_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_interactions_chain_scope binds key, env fallback, endpoint, project, and agent."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_GEMINI_BASE_URL", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_API_VERSION", raising=False)

    monkeypatch.setenv("GEMINI_API_KEY", "env-key-1")
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key=None, interactions_api=True
    )
    cfg = GenerateConfig()
    s1 = api._interactions_chain_scope(api._http_options(cfg), cfg)

    monkeypatch.setenv("GEMINI_API_KEY", "env-key-2")
    s2 = api._interactions_chain_scope(api._http_options(cfg), cfg)
    assert s1 != s2

    agent_cfg = GenerateConfig(extra_body={"agent": "deep-research-pro"})
    assert s2 != api._interactions_chain_scope(api._http_options(agent_cfg), agent_cfg)

    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://proxy.example.invalid")
    assert s2 != api._interactions_chain_scope(api._http_options(cfg), cfg)

    v1 = GoogleGenAIAPI(
        "vertex/gemini-4-hydrogen",
        base_url=None,
        api_key=None,
        interactions_api=True,
        project="proj-a",
        location="global",
    )
    v2 = GoogleGenAIAPI(
        "vertex/gemini-4-hydrogen",
        base_url=None,
        api_key=None,
        interactions_api=True,
        project="proj-b",
        location="global",
    )
    assert v1._interactions_chain_scope(
        v1._http_options(cfg), cfg
    ) != v2._interactions_chain_scope(v2._http_options(cfg), cfg)

    # Under OAuth, credentials headers override http_options.headers (like model_client).
    class _FakeOAuthCreds:
        def headers(self, quota_project: str | None) -> dict[str, str]:
            return (
                {"x-goog-user-project": quota_project}
                if quota_project is not None
                else {}
            )

    monkeypatch.setattr(api, "_oauth", True)
    monkeypatch.setattr(api, "_credentials", _FakeOAuthCreds())
    opts_with_header = api._http_options(cfg).model_copy(
        update={"headers": {"x-goog-user-project": "header-proj"}}
    )
    monkeypatch.setattr(api, "_quota_project_id", "quota-a")
    qa = api._interactions_chain_scope(opts_with_header, cfg)
    monkeypatch.setattr(api, "_quota_project_id", "quota-b")
    qb = api._interactions_chain_scope(opts_with_header, cfg)
    assert qa != qb


@skip_if_trio
async def test_deferred_suppresses_auto_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """service_tier='deferred' suppresses implicit on_stream auto-streaming."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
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


async def test_uncheckpointed_restart_and_status_update_failure() -> None:
    """Uncheckpointed reconnect drops partial state; failed status_update raises."""
    acc = InteractionsStreamAccumulator()
    for ev in (
        {
            "event_type": "interaction.created",
            "interaction": {"id": "hop_a", "model": "gemini-4-hydrogen"},
        },
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "model_output", "content": []},
        },
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "text", "text": "STALE_PARTIAL"},
        },
        {
            "event_type": "interaction.created",
            "interaction": {"id": "hop_b", "model": "gemini-4-hydrogen"},
        },
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "model_output", "content": []},
        },
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "text", "text": "CLEAN_FINAL"},
        },
        {"event_type": "step.stop", "index": 0},
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "hop_b",
                "model": "gemini-4-hydrogen",
                "status": "completed",
            },
        },
    ):
        await acc.process_event(ev)
    final = acc.finalize_on_eof()
    assert final is not None
    assert "STALE_PARTIAL" not in json.dumps(final)
    assert final["steps"][0]["content"][0]["text"] == "CLEAN_FINAL"

    acc_fail = InteractionsStreamAccumulator()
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


@skip_if_trio
async def test_zero_arg_stream_tool_call_and_gc_cross_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero-arg streamed function_call emits event + progress; cross-replay keeps sig."""
    import base64

    from inspect_ai._util.content import ContentToolUse
    from inspect_ai.model import ChatMessageUser
    from inspect_ai.model._providers.google import parts_from_server_tool_use

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    seen_events: list[Any] = []
    progress_calls: list[int | None] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers._google_interactions_stream.report_model_stream_progress",
        lambda tokens=None: progress_calls.append(tokens),
    )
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
                    {
                        "event_type": "step.stop",
                        "index": 0,
                        "usage": {"total_output_tokens": 7},
                    },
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
    assert 7 in progress_calls

    sig_b64 = base64.b64encode(b"exec-sig").decode("ascii").rstrip("=")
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
                    "signature": sig_b64,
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
    assert gc_parts[0].thought_signature == b"exec-sig"
    assert gc_parts[1].code_execution_result is not None
    assert gc_parts[1].code_execution_result.output == "1\n"

    # Non-base64 thought_signature on cross-replay logs warning instead of raising.
    bad_tu = ContentToolUse(
        tool_type="code_execution",
        id="ce_2",
        name="code_execution",
        arguments='{"language": "bash", "code": "ls"}',
        result="",
        internal={
            "interactions_steps": [
                {
                    "type": "code_execution_call",
                    "id": "ce_2",
                    "signature": "!!!not-base64!!!",
                    "arguments": {"language": "bash", "code": "ls"},
                }
            ]
        },
    )
    bad_parts = parts_from_server_tool_use(bad_tu)
    assert len(bad_parts) == 1
    assert bad_parts[0].thought_signature is None
    assert bad_parts[0].executable_code is not None
    assert bad_parts[0].executable_code.language is not None
    assert bad_parts[0].executable_code.language.value == "BASH"


@pytest.mark.anyio
@skip_if_trio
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
@skip_if_trio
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
        c.reasoning
        for c in out.message.content
        if isinstance(c, ContentReasoning) and c.redacted and c.reasoning
    ]
    assert sigs == ["sig_leg1"]
    assert all(
        c.signature is None
        for c in out.message.content
        if isinstance(c, ContentReasoning)
    )


@pytest.mark.anyio
@skip_if_trio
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


@skip_if_trio
async def test_continuation_interrupted_error_unwrapping_and_billing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrapped 401, 400 (with partial usage), and limit:0 429 are classified cleanly."""
    req = httpx.Request("POST", "https://example.com/v1beta/interactions")
    auth_ex = interactions_errors.AuthenticationError(
        "expired token",
        response=httpx.Response(401, request=req),
        body={"error": {"code": "unauthenticated", "message": "expired"}},
    )
    wrapped_auth = ContinuationInterruptedError("hop 2 auth")
    wrapped_auth.__cause__ = auth_ex
    assert is_interactions_auth_failure(wrapped_auth) is True

    quota_zero = interactions_errors.RateLimitError(
        "Quota exceeded: limit: 0 for model",
        response=httpx.Response(429, request=req),
        body={"error": {"code": "rate_limit_exceeded", "message": "limit: 0"}},
    )
    wrapped_quota = ContinuationInterruptedError("hop 2 quota")
    wrapped_quota.__cause__ = quota_zero
    assert should_retry_interactions_error(quota_zero) == RetryDecision.no()
    assert should_retry_interactions_error(wrapped_quota) == RetryDecision.no()
    bare_api = GoogleGenAIAPI.__new__(GoogleGenAIAPI)
    transient_gi = GoogleInteractionsError("internal", code="internal", retryable=True)
    assert bare_api.should_retry(transient_gi) == RetryDecision.transient()

    # Wrapped 400 refusal preserves partial_interaction usage and marks _rejection=False.
    bad_req = interactions_errors.BadRequestError(
        "blocked on hop 2",
        response=httpx.Response(400, request=req),
        body={"error": {"code": "safety", "message": "Blocked on hop 2"}},
    )
    wrapped_bad = ContinuationInterruptedError(
        "hop 2 blocked",
        partial_interaction={
            "id": "int_h1",
            "status": "requires_continuation",
            "steps": [
                {"type": "model_output", "content": [{"type": "text", "text": "p1"}]}
            ],
            "usage": {
                "initial_input_tokens": 120,
                "total_input_tokens": 120,
                "total_output_tokens": 40,
                "total_tokens": 160,
            },
        },
    )
    wrapped_bad.__cause__ = bad_req

    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    api = GoogleGenAIAPI("gemini-4-hydrogen", None, None, GenerateConfig())
    fake_client = MagicMock()
    fake_client.vertexai = False
    fake_client._api_client._http_options.base_url = None
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(side_effect=wrapped_bad)

    result, _ = await generate_interactions(
        client=fake_client,
        http_hooks=HttpHooks(),
        model_name="gemini-4-hydrogen",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert not isinstance(result, Exception)
    assert result.stop_reason == "content_filter"
    assert result._rejection is False
    assert result.usage is not None
    assert result.usage.input_tokens == 120
    assert result.usage.output_tokens == 40
    assert result.input_context_tokens == 120

    # Unwrapped zero-usage 400 refusal sets _rejection=True; optional error.usage sets False.
    fake_client.aio.interactions.create = AsyncMock(side_effect=bad_req)
    rej, _ = await generate_interactions(
        client=fake_client,
        http_hooks=HttpHooks(),
        model_name="gemini-4-hydrogen",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert not isinstance(rej, Exception)
    assert rej._rejection is True

    billed_400 = interactions_errors.BadRequestError(
        "blocked with usage",
        response=httpx.Response(400, request=req),
        body={
            "error": {
                "code": "safety",
                "message": "Blocked",
                "usage": {
                    "total_input_tokens": 50,
                    "total_output_tokens": 5,
                    "total_tokens": 55,
                },
            }
        },
    )
    fake_client.aio.interactions.create = AsyncMock(side_effect=billed_400)
    billed_res, _ = await generate_interactions(
        client=fake_client,
        http_hooks=HttpHooks(),
        model_name="gemini-4-hydrogen",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert not isinstance(billed_res, Exception)
    assert billed_res._rejection is False
    assert billed_res.usage is not None
    assert billed_res.usage.total_tokens == 55


@skip_if_trio
async def test_oauth_dynamic_refresh_during_background_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """use_adc=True injects fresh tokens per request and retries poll 401 without cancel."""
    from unittest.mock import MagicMock

    tokens = iter(["tok_2", "tok_3"])
    creds = MagicMock()
    creds.token = "tok_1"
    creds.valid = True

    def _refresh(_req: Any) -> None:
        creds.token = next(tokens)
        creds.valid = True

    creds.refresh.side_effect = _refresh
    seen_auth: list[str | None] = []
    cancel_called = False

    def _handle(req: httpx.Request) -> httpx.Response:
        nonlocal cancel_called
        seen_auth.append(req.headers.get("authorization"))
        if str(req.url).endswith("/cancel"):
            cancel_called = True
            return _json_response({"id": "bg_oauth", "status": "cancelled"})
        if req.method == "POST":
            return _json_response(
                {
                    "id": "bg_oauth",
                    "status": "in_progress",
                    "model": "gemini-4-hydrogen",
                }
            )
        if len(seen_auth) == 2:
            return _json_response(
                {"error": {"code": "unauthenticated", "message": "token expired"}},
                status_code=401,
            )
        return _json_response(
            _make_interaction(interaction_id="bg_oauth", text="fresh")
        )

    transport = _StubTransport([_handle, _handle, _handle])
    _patch_default_async_client(monkeypatch, transport)

    async def _ensure_valid() -> None:
        if creds.token is None:
            _refresh(None)
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(
        "inspect_ai.model._providers.google.resolve_google_credentials",
        lambda _scopes: type(
            "_FakeCreds",
            (),
            {
                "ensure_valid": staticmethod(_ensure_valid),
                "invalidate": staticmethod(lambda: setattr(creds, "token", None)),
                "headers": staticmethod(
                    lambda qp: {
                        "Authorization": f"Bearer {creds.token}",
                        **({"x-goog-user-project": qp} if qp else {}),
                    }
                ),
            },
        )(),
    )
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.0,),
    )
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        background=True,
        use_adc=True,
        quota_project_id="proj-q",
        memoize=False,
    ) as model:
        out = await model.generate("poll oauth")
        assert out.completion == "fresh"
    assert cancel_called is False
    assert seen_auth == ["Bearer tok_1", "Bearer tok_1", "Bearer tok_2"]


async def test_background_timeout_cancels_and_shares_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Background polling cancels on timeout expiry (including 0 remaining budget)."""
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._providers.google_interactions import (
        _wait_for_background_interaction,
    )

    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.05,),
    )
    resource = MagicMock()
    resource.get = AsyncMock(
        return_value={
            "id": "bg_to",
            "status": "in_progress",
            "model": "gemini-4-hydrogen",
        }
    )
    resource.cancel = AsyncMock(return_value={"id": "bg_to", "status": "cancelled"})

    with pytest.raises(TimeoutError):
        await _wait_for_background_interaction(
            resource,
            {"id": "bg_to", "status": "in_progress"},
            "gemini-4-hydrogen",
            timeout_seconds=0.02,
        )
    resource.cancel.assert_awaited_once_with("bg_to")

    resource.cancel.reset_mock()
    with pytest.raises(TimeoutError):
        await _wait_for_background_interaction(
            resource,
            {"id": "bg_expired", "status": "in_progress"},
            "gemini-4-hydrogen",
            timeout_seconds=0.0,
        )
    resource.cancel.assert_awaited_once_with("bg_expired")


@skip_if_trio
async def test_background_streaming_non_terminal_eof_polls_and_merges_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """background=True + streaming=True hands off in_progress EOF to interactions.get."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.0,),
    )
    transport = _StubTransport(
        [
            _sse_response(
                [
                    {
                        "event_type": "interaction.created",
                        "interaction": {
                            "id": "bg_s1",
                            "model": "gemini-4-hydrogen",
                            "status": "in_progress",
                        },
                    },
                    {
                        "event_type": "interaction.completed",
                        "interaction": {
                            "id": "bg_s1",
                            "model": "gemini-4-hydrogen",
                            "status": "requires_continuation",
                            "usage": {
                                "total_input_tokens": 100,
                                "total_output_tokens": 10,
                                "total_tokens": 110,
                            },
                        },
                    },
                    {
                        "event_type": "interaction.status_update",
                        "interaction_id": "bg_s2",
                        "status": "in_progress",
                    },
                ]
            ),
            _json_response(
                {
                    "id": "bg_s2",
                    "model": "gemini-4-hydrogen",
                    "status": "completed",
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": "done bg"}],
                        }
                    ],
                    "usage": {
                        "total_input_tokens": 250,
                        "total_output_tokens": 20,
                        "total_tokens": 270,
                    },
                }
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        background=True,
        streaming=True,
        memoize=False,
    ) as model:
        out = await model.generate("stream bg")
    assert out.completion == "done bg"
    assert out.input_context_tokens == 100
    assert out.usage is not None
    assert out.usage.output_tokens == 30


async def test_stream_delta_snapshot_metadata_usage_and_unmeasured_hop1() -> None:
    """Server-tool deltas replace snapshots; unmeasured hop-1 keeps input_context None."""
    from inspect_ai.model._providers._google_interactions_output import (
        interactions_model_output,
    )

    acc = InteractionsStreamAccumulator()
    for ev in (
        {"event_type": "interaction.created", "interaction": {"id": "h1"}},
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "google_search_result", "call_id": "gs1", "result": []},
        },
        {
            "event_type": "step.delta",
            "index": 0,
            "metadata": {
                "total_usage": {"total_input_tokens": 0, "total_output_tokens": 0}
            },
            "delta": {
                "type": "google_search_result",
                "result": [{"title": "A", "url": "https://a.example"}],
            },
        },
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {
                "type": "google_search_result",
                "result": [
                    {"title": "A", "url": "https://a.example"},
                    {"title": "B", "url": "https://b.example"},
                ],
            },
        },
        {"event_type": "step.stop", "index": 0},
        {
            "event_type": "interaction.status_update",
            "interaction_id": "h1",
            "status": "in_progress",
            "continuation_token": "tok_unmeasured",
        },
        {"event_type": "interaction.created", "interaction": {"id": "h2"}},
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "h2",
                "status": "completed",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "ok"}],
                    }
                ],
                "usage": {
                    "total_input_tokens": 999,
                    "total_output_tokens": 5,
                    "total_tokens": 1004,
                },
            },
        },
    ):
        await acc.process_event(ev)

    terminal = acc.finalize_on_eof()
    assert terminal is not None
    assert len(terminal["steps"][0]["result"]) == 2
    assert "initial_input_tokens" not in terminal["usage"]
    out = interactions_model_output(terminal, "gemini-4-hydrogen", is_continued=True)
    assert out.input_context_tokens is None

    # Positive step.delta.metadata.total_usage is retained on subsequent SSE failure.
    acc_meta = InteractionsStreamAccumulator()
    await acc_meta.process_event(
        {"event_type": "interaction.created", "interaction": {"id": "hm"}}
    )
    await acc_meta.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "metadata": {
                "total_usage": {
                    "total_input_tokens": 80,
                    "total_output_tokens": 12,
                    "total_tokens": 92,
                }
            },
            "delta": {"type": "text", "text": "partial"},
        }
    )
    await acc_meta.process_event(
        {
            "event_type": "error",
            "error": {"code": "safety", "message": "blocked mid-stream"},
        }
    )
    err_term = acc_meta.finalize_on_eof()
    assert err_term is not None
    assert err_term["usage"]["total_tokens"] == 92
    assert acc_meta.delivered is True


@skip_if_trio
async def test_stream_checkpoint_resume_no_false_http_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-hop streaming continuation must not emit report_http_retry()."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    retries: list[Any] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.util.hooks.report_http_retry",
        lambda **kw: retries.append(kw),
    )
    transport = _StubTransport(
        [
            _sse_response(
                [
                    {"event_type": "interaction.created", "interaction": {"id": "c1"}},
                    {
                        "event_type": "step.start",
                        "index": 0,
                        "step": {"type": "model_output", "content": []},
                    },
                    {
                        "event_type": "step.delta",
                        "index": 0,
                        "delta": {"type": "text", "text": "A"},
                    },
                    {"event_type": "step.stop", "index": 0},
                    {
                        "event_type": "interaction.completed",
                        "interaction": {
                            "id": "c1",
                            "status": "requires_continuation",
                            "continuation_token": "ct_1",
                            "usage": {
                                "total_input_tokens": 10,
                                "total_output_tokens": 1,
                                "total_tokens": 11,
                            },
                        },
                    },
                ]
            ),
            _sse_response(
                [
                    {"event_type": "interaction.created", "interaction": {"id": "c2"}},
                    {
                        "event_type": "step.start",
                        "index": 0,
                        "step": {"type": "model_output", "content": []},
                    },
                    {
                        "event_type": "step.delta",
                        "index": 0,
                        "delta": {"type": "text", "text": "B"},
                    },
                    {"event_type": "step.stop", "index": 0},
                    {
                        "event_type": "interaction.completed",
                        "interaction": {
                            "id": "c2",
                            "status": "completed",
                            "usage": {
                                "total_input_tokens": 20,
                                "total_output_tokens": 1,
                                "total_tokens": 21,
                            },
                        },
                    },
                ]
            ),
        ]
    )
    _patch_default_async_client(monkeypatch, transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        streaming=True,
        memoize=False,
    ) as model:
        out = await model.generate("hi")
    assert out.completion == "AB"
    assert retries == []


def test_default_generate_content_has_zero_eager_interactions_imports() -> None:
    """Default GenerateContent import, init, tool routing, and httpx retry stay lazy."""
    import subprocess
    import sys

    script = (
        "import sys, httpx\n"
        "from inspect_ai.model import GenerateConfig\n"
        "from inspect_ai.model._providers.google import GoogleGenAIAPI\n"
        "from inspect_ai.tool import ToolInfo\n"
        "api = GoogleGenAIAPI('gemini-4-hydrogen', None, 'test-key', GenerateConfig(), "
        "safety_settings={'harassment': 'block_none'})\n"
        "t = ToolInfo(name='echo', description='echo', "
        "options={'url_context': False, 'google_maps': None})\n"
        "assert api.uses_interactions_api([t], GenerateConfig()) is False\n"
        "api.should_retry(httpx.ReadTimeout('timeout'))\n"
        "loaded = [k for k in sys.modules if 'google_interactions' in k]\n"
        "assert loaded == [], loaded\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_USE_ADC")
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@skip_if_trio
async def test_managed_client_shields_aclose_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-await cancellation still completes owned httpx.AsyncClient.aclose()."""
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    closed = False
    started = anyio.Event()

    class _SlowCloseClient(httpx.AsyncClient):
        async def aclose(self) -> None:
            nonlocal closed
            await anyio.lowlevel.checkpoint()
            await super().aclose()
            closed = True

    monkeypatch.setattr(
        "inspect_ai.model._providers.google.default_async_client",
        lambda **kw: _SlowCloseClient(transport=_StubTransport([])),
    )
    api = GoogleGenAIAPI("gemini-4-hydrogen", None, None, GenerateConfig())

    async def _worker() -> None:
        async with api._managed_client(for_interactions=True):
            started.set()
            await anyio.sleep_forever()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_worker)
        await started.wait()
        tg.cancel_scope.cancel()

    assert closed is True


@skip_if_trio
async def test_extra_body_precedence_warning_and_timeout_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Conflicting extra_body store/background/service_tier warn; timeout forwards."""
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    api = GoogleGenAIAPI("gemini-4-hydrogen", None, None, GenerateConfig())
    fake_client = MagicMock()
    fake_client.vertexai = False
    fake_client._api_client._http_options.base_url = None
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(
        return_value=_make_interaction(interaction_id="", text="ok")
    )

    with caplog.at_level("WARNING"):
        await generate_interactions(
            client=fake_client,
            http_hooks=HttpHooks(),
            model_name="gemini-4-hydrogen",
            input=[],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(
                timeout=42,
                extra_body={"store": True, "service_tier": "flex"},
            ),
            model_info=api,
            interactions_store=False,
            background=None,
            service_tier="standard",
            streaming=False,
        )
    _, kwargs = fake_client.aio.interactions.create.call_args
    assert kwargs["timeout"] == 42.0
    assert kwargs["store"] is False
    assert kwargs["service_tier"] == "standard"
    warnings = "\n".join(r.message for r in caplog.records)
    assert "interactions_store" in warnings
    assert "service_tier" in warnings


@pytest.mark.anyio
async def test_stream_error_usage_dedup_fresher_usage_and_top_level_usage() -> None:
    # 1. Same-hop error.usage replaces in-flight usage (no double-count), and
    #    a later empty/all-zero usage does not overwrite reported usage.
    acc = InteractionsStreamAccumulator()
    await acc.process_event(
        {"event_type": "interaction.created", "interaction": {"id": "int_u1"}}
    )
    await acc.process_event(
        {
            "event_type": "interaction.status_update",
            "interaction_id": "int_u1",
            "status": "in_progress",
            "continuation_token": "ckpt_1",
            "usage": {"total_input_tokens": 50, "total_output_tokens": 5},
        }
    )
    await acc.process_event(
        {
            "event_type": "step.stop",
            "index": 0,
            "usage": {"total_input_tokens": 80, "total_output_tokens": 12},
        }
    )
    # Empty/all-zero usage must be ignored once real usage was observed.
    await acc.process_event(
        {
            "event_type": "step.stop",
            "index": 1,
            "usage": {"total_input_tokens": 0, "total_output_tokens": 0},
        }
    )
    snap = acc.latest_usage_snapshot()
    assert snap is not None
    assert snap["total_input_tokens"] == 80
    assert snap["total_output_tokens"] == 12

    # Same-hop extra_usage replaces in-flight rather than summing.
    same_hop = acc.latest_usage_snapshot(
        extra_usage={"total_input_tokens": 90, "total_output_tokens": 15}
    )
    assert same_hop is not None
    assert same_hop["total_input_tokens"] == 90
    assert same_hop["total_output_tokens"] == 15

    # Next-hop checkpoint resume sums in-flight + extra_usage.
    next_hop = acc.latest_usage_snapshot(
        extra_usage={"total_input_tokens": 110, "total_output_tokens": 4},
        extra_is_next_hop=True,
    )
    assert next_hop is not None
    assert next_hop["total_input_tokens"] == 190
    assert next_hop["total_output_tokens"] == 16

    # 2. Top-level usage on SSE error event is preserved on convertible failure.
    acc_err = InteractionsStreamAccumulator()
    await acc_err.process_event(
        {
            "event_type": "error",
            "error": {"code": "safety", "message": "Blocked by safety"},
            "usage": {
                "total_input_tokens": 44,
                "total_output_tokens": 2,
                "total_tokens": 46,
            },
        }
    )
    term = acc_err.finalize_on_eof()
    assert term is not None
    assert term["status"] == "failed"
    assert term["usage"]["total_input_tokens"] == 44


@pytest.mark.anyio
@skip_if_trio
async def test_stream_unresumable_requires_continuation_returns_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _StubTransport(
        [
            _sse_response(
                [
                    {
                        "event_type": "interaction.created",
                        "interaction": {
                            "id": "int_unres",
                            "model": "gemini-4-hydrogen",
                        },
                    },
                    {
                        "event_type": "step.start",
                        "index": 0,
                        "step": {"type": "model_output"},
                    },
                    {
                        "event_type": "step.delta",
                        "index": 0,
                        "delta": {"type": "text", "text": "Partial answer"},
                    },
                    {
                        "event_type": "interaction.completed",
                        "interaction": {
                            "id": "int_unres",
                            "model": "gemini-4-hydrogen",
                            "status": "requires_continuation",
                            "usage": {
                                "total_input_tokens": 30,
                                "total_output_tokens": 100,
                                "total_tokens": 130,
                            },
                        },
                    },
                ]
            )
        ]
    )
    _patch_default_async_client(monkeypatch, transport)
    model = get_model(
        "google/gemini-4-hydrogen",
        api_key="test-key",
        interactions_api=True,
        streaming=True,
    )
    output = await model.generate("Write a very long story")
    assert output.stop_reason == "max_tokens"
    assert output.completion == "Partial answer"
    assert output.usage is not None
    assert output.usage.input_tokens == 30


@pytest.mark.anyio
@skip_if_trio
async def test_stream_background_handoff_prepends_prior_steps_and_avoids_double_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    # Case 1: Hop 1 completed requires_continuation, Hop 2 streamed a partial step
    # then ended in_progress; polling int_2 returns Hop 2's full steps with leading user_input.
    async def _hop_stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "event_type": "interaction.created",
            "interaction": {"id": "int_h1", "model": "gemini-4-hydrogen"},
        }
        yield {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "int_h1",
                "model": "gemini-4-hydrogen",
                "status": "requires_continuation",
                "continuation_token": "tok_2",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "Part 1. "}],
                    }
                ],
                "usage": {
                    "total_input_tokens": 100,
                    "total_output_tokens": 10,
                    "total_tokens": 110,
                },
            },
        }
        yield {
            "event_type": "interaction.created",
            "interaction": {
                "id": "int_h2",
                "model": "gemini-4-hydrogen",
                "status": "in_progress",
            },
        }
        yield {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "model_output"},
        }
        yield {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "text", "text": "Part 2 partial"},
        }

    fake_client = MagicMock()
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(return_value=_hop_stream())
    fake_client.aio.interactions.get = AsyncMock(
        return_value={
            "id": "int_h2",
            "model": "gemini-4-hydrogen",
            "status": "completed",
            "steps": [
                {"type": "user_input", "content": [{"type": "text", "text": "go"}]},
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Part 2 full."}],
                },
            ],
            "usage": {
                "total_input_tokens": 140,
                "total_output_tokens": 20,
                "total_tokens": 160,
            },
        }
    )
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.0,),
    )
    res, _ = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="go")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=True,
        background=True,
        service_tier=None,
        streaming=True,
    )
    assert not isinstance(res, Exception)
    assert res.completion == "Part 1. Part 2 full."
    assert res.usage is not None
    assert res.usage.input_tokens == 240
    assert res.usage.output_tokens == 30
    assert res.input_context_tokens == 100

    # Case 2: Polling an already-committed interaction_id must not double-count usage.
    async def _committed_in_progress_stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "int_same",
                "model": "gemini-4-hydrogen",
                "status": "in_progress",
                "steps": [],
                "usage": {
                    "total_input_tokens": 50,
                    "total_output_tokens": 5,
                    "total_tokens": 55,
                },
            },
        }

    fake_client.aio.interactions.create = AsyncMock(
        return_value=_committed_in_progress_stream()
    )
    fake_client.aio.interactions.get = AsyncMock(
        return_value={
            "id": "int_same",
            "model": "gemini-4-hydrogen",
            "status": "completed",
            "steps": [
                {"type": "model_output", "content": [{"type": "text", "text": "Done"}]}
            ],
            "usage": {
                "total_input_tokens": 50,
                "total_output_tokens": 15,
                "total_tokens": 65,
            },
        }
    )
    res2, _ = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="go")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=True,
        background=True,
        service_tier=None,
        streaming=True,
    )
    assert not isinstance(res2, Exception)
    assert res2.usage is not None
    assert res2.usage.input_tokens == 50
    assert res2.usage.output_tokens == 15


@pytest.mark.anyio
async def test_multi_hop_error_input_context_tokens() -> None:
    from inspect_ai.model._providers.google_interactions import _collect_error_billing

    # 1. Unary partial with unmeasured Hop 1 -> input_context_tokens is None.
    b1 = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 150, "total_output_tokens": 5}}},
        partial_interaction={"id": "h1", "steps": [{"type": "model_output"}]},
        accumulator=None,
        is_continuation=True,
    )
    assert b1.usage is not None and b1.usage.input_tokens == 150
    assert b1.input_context_tokens is None

    # 2. Single-hop measured unary partial + Hop 2 error.usage -> preserves Hop 1 input context.
    b2 = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 150, "total_output_tokens": 5}}},
        partial_interaction={
            "id": "h1",
            "continuation_ids": ["h1"],
            "usage": {"total_input_tokens": 100, "total_output_tokens": 10},
        },
        accumulator=None,
        is_continuation=True,
    )
    assert b2.usage is not None and b2.usage.input_tokens == 250
    assert b2.input_context_tokens == 100

    # 3. Multi-hop unary partial without initial_input_tokens -> input_context_tokens is None.
    b3 = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 180, "total_output_tokens": 5}}},
        partial_interaction={
            "id": "h2",
            "continuation_ids": ["h1", "h2"],
            "usage": {"total_input_tokens": 250, "total_output_tokens": 20},
        },
        accumulator=None,
        is_continuation=True,
    )
    assert b3.usage is not None and b3.usage.input_tokens == 430
    assert b3.input_context_tokens is None

    # 4. Hop 2 streaming error after measured Hop 1 preserves Hop 1 first_hop_input_tokens.
    acc_h2 = InteractionsStreamAccumulator()
    await acc_h2.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "h1",
                "status": "requires_continuation",
                "continuation_token": "tok",
                "usage": {"total_input_tokens": 100, "total_output_tokens": 10},
            },
        }
    )
    b4 = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 160, "total_output_tokens": 3}}},
        partial_interaction=None,
        accumulator=acc_h2,
        is_continuation=True,
    )
    assert b4.usage is not None and b4.usage.input_tokens == 260
    assert b4.input_context_tokens == 100

    # 5. Pre-stream checkpoint resume 400: unmeasured Hop 1 -> None; measured Hop 1 -> summed + Hop 1 ctx.
    acc_unmeas = InteractionsStreamAccumulator()
    await acc_unmeas.process_event(
        {
            "event_type": "interaction.status_update",
            "interaction_id": "h1",
            "status": "in_progress",
            "continuation_token": "c1",
        }
    )
    b5 = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 120, "total_output_tokens": 2}}},
        partial_interaction=None,
        accumulator=acc_unmeas,
        is_continuation=True,
    )
    assert b5.usage is not None and b5.usage.input_tokens == 120
    assert b5.input_context_tokens is None

    acc_meas = InteractionsStreamAccumulator()
    await acc_meas.process_event(
        {
            "event_type": "interaction.status_update",
            "interaction_id": "h1",
            "status": "in_progress",
            "continuation_token": "c1",
            "usage": {"total_input_tokens": 70, "total_output_tokens": 8},
        }
    )
    b6 = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 120, "total_output_tokens": 2}}},
        partial_interaction=None,
        accumulator=acc_meas,
        is_continuation=True,
    )
    assert b6.usage is not None and b6.usage.input_tokens == 190
    assert b6.input_context_tokens == 70


@pytest.mark.anyio
@skip_if_trio
async def test_background_poll_and_cancel_strip_inspect_and_request_id_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    fake_client = MagicMock()
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(
        return_value={"id": "bg_hdr", "status": "in_progress"}
    )
    fake_client.aio.interactions.get = AsyncMock(
        return_value=_make_interaction(interaction_id="bg_hdr", text="done")
    )
    fake_client.aio.interactions.cancel = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.0,),
    )
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    headers = {
        "X-Inspect-Context": "signed-ctx",
        "X-IRID": "caller-irid",
        "X-Custom-Header": "keep-me",
    }
    res, _ = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="hi")],
        [],
        "auto",
        GenerateConfig(extra_headers=headers),
        model_info=api,
        interactions_store=True,
        background=True,
        service_tier=None,
        streaming=False,
    )
    assert not isinstance(res, Exception)
    _, poll_kwargs = fake_client.aio.interactions.get.call_args
    assert poll_kwargs["extra_headers"] == {"X-Custom-Header": "keep-me"}

    # Verify cancel also strips x-inspect-context and x-irid on timeout.
    fake_client.aio.interactions.create = AsyncMock(
        return_value={"id": "bg_cancel", "status": "in_progress"}
    )
    with pytest.raises(TimeoutError):
        await generate_interactions(
            fake_client,
            HttpHooks(),
            "gemini-4-hydrogen",
            [ChatMessageUser(content="hi")],
            [],
            "auto",
            GenerateConfig(timeout=0, extra_headers=headers),
            model_info=api,
            interactions_store=True,
            background=True,
            service_tier=None,
            streaming=False,
        )
    _, cancel_kwargs = fake_client.aio.interactions.cancel.call_args
    assert cancel_kwargs["extra_headers"] == {"X-Custom-Header": "keep-me"}


@pytest.mark.anyio
@skip_if_trio
async def test_echoed_mcp_server_headers_redacted_in_response_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.log._samples import set_active_model_event_call
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model_call import ModelCall
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks
    from inspect_ai.tool._tool_info import REDACTED

    captured_calls: list[ModelCall] = []

    def _capture_call(**kwargs: Any) -> ModelCall:
        mc = set_active_model_event_call(**kwargs)
        captured_calls.append(mc)
        return mc

    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions.set_active_model_event_call",
        _capture_call,
    )

    echoed_tools = [
        {
            "type": "mcp_server",
            "name": "srv",
            "url": "https://mcp.example.com",
            "headers": {"Authorization": "Bearer super-secret"},
        }
    ]
    fake_client = MagicMock()
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(
        return_value=_make_interaction(tools=echoed_tools)
    )
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    _, call = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="hi")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert call.response is not None
    assert "super-secret" not in json.dumps(call.response)
    resp_tools = call.response["tools"]
    assert isinstance(resp_tools, list) and isinstance(resp_tools[0], dict)
    resp_headers = resp_tools[0]["headers"]
    assert isinstance(resp_headers, dict)
    assert resp_headers["Authorization"] == REDACTED

    # Failed interaction without errors list stores redacted payload in model_call.response.
    fake_client.aio.interactions.create = AsyncMock(
        return_value={"id": "int_fail", "status": "failed", "tools": echoed_tools}
    )
    with pytest.raises(GoogleInteractionsError):
        await generate_interactions(
            fake_client,
            HttpHooks(),
            "gemini-4-hydrogen",
            [ChatMessageUser(content="hi")],
            [],
            "auto",
            GenerateConfig(),
            model_info=api,
            interactions_store=False,
            background=None,
            service_tier=None,
            streaming=False,
        )
    assert captured_calls[-1].error is True
    assert captured_calls[-1].response is not None
    assert "super-secret" not in json.dumps(captured_calls[-1].response)
    fail_tools = captured_calls[-1].response["tools"]
    assert isinstance(fail_tools, list) and isinstance(fail_tools[0], dict)
    fail_headers = fail_tools[0]["headers"]
    assert isinstance(fail_headers, dict)
    assert fail_headers["Authorization"] == REDACTED

    # HTTP 400 with nested echoed tools and JSON-string body are both redacted, and exception text is scrubbed.
    req = httpx.Request(
        "POST", "https://generativelanguage.googleapis.com/v1beta/interactions"
    )
    resp = httpx.Response(400, request=req)
    bad_req = interactions_errors.BadRequestError(
        "Error code: 400 - Bearer super-secret",
        response=resp,
        body={"error": {"message": "bad", "details": echoed_tools}},
    )
    fake_client.aio.interactions.create = AsyncMock(side_effect=bad_req)
    bad_res, err_call = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="hi")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert err_call.error is True
    assert err_call.response is not None
    assert "super-secret" not in json.dumps(err_call.response)
    assert isinstance(bad_res, Exception)
    assert "super-secret" not in str(bad_res)

    json_str_body = json.dumps({"error": {"message": "bad"}, "tools": echoed_tools})
    bad_str_req = interactions_errors.BadRequestError(
        f"Error code: 400 - {json_str_body}",
        response=resp,
        body=json_str_body,
    )
    fake_client.aio.interactions.create = AsyncMock(side_effect=bad_str_req)
    bad_str_res, str_err_call = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="hi")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert str_err_call.error is True
    assert str_err_call.response is not None
    assert "super-secret" not in json.dumps(str_err_call.response)
    assert isinstance(bad_str_res, Exception)
    assert "super-secret" not in str(bad_str_res)

    # URL-only credentials (no MCP headers) and chained __cause__ / __context__
    # exceptions are scrubbed across body, message, and str().
    url_only_payload: dict[str, Any] = {
        "tools": [
            {
                "type": "mcp_server",
                "name": "srv",
                "url": "https://user:pass@mcp.example.com/mcp?token=query-secret&v=1",
            }
        ],
        "webhook_config": {
            "uris": ["https://hooks.example.com/cb?sig=hook-sig&env=prod"]
        },
    }
    url_only_json = json.dumps(url_only_payload)

    class _FakeCauseError(Exception):
        def __init__(self, message: str, body: str) -> None:
            super().__init__(message)
            self.message = message
            self.body = body

        def __str__(self) -> str:
            return self.message

    cause_err = _FakeCauseError(f"API error: {url_only_json}", url_only_json)
    ctx_err = RuntimeError(f"context: {url_only_json}")
    bad_url_req = interactions_errors.BadRequestError(
        f"Error code: 400 - {url_only_payload}",
        response=resp,
        body=url_only_payload,
    )
    bad_url_req.__cause__ = cause_err
    bad_url_req.__context__ = ctx_err
    fake_client.aio.interactions.create = AsyncMock(side_effect=bad_url_req)
    bad_url_res, url_err_call = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="hi")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert isinstance(bad_url_res, Exception)
    assert url_err_call.response is not None
    for secret in ("user:pass", "query-secret", "hook-sig"):
        assert secret not in json.dumps(url_err_call.response)
        assert secret not in json.dumps(getattr(bad_url_res, "body", None))
        assert secret not in str(getattr(bad_url_res, "message", ""))
        assert secret not in str(bad_url_res)
        assert secret not in str(cause_err)
        assert secret not in cause_err.body
        assert secret not in str(ctx_err)
    assert "v=1" in str(bad_url_res)
    assert "env=prod" in str(cause_err)


@pytest.mark.anyio
@skip_if_trio
async def test_invalid_extra_body_generation_config_agent_config_and_flex_safety_init() -> (
    None
):
    from unittest.mock import MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    # service_tier="flex" always routes to Interactions, so future safety categories pass __init__.
    flex_api = GoogleGenAIAPI(
        "gemini-4-hydrogen",
        base_url=None,
        api_key="test-key",
        service_tier="flex",
        safety_settings={"future_interactions_category": "off"},
    )
    assert flex_api._always_uses_interactions_api() is True

    fake_client = MagicMock()
    with pytest.raises(ValueError, match="agent_config requires extra_body.agent"):
        await generate_interactions(
            fake_client,
            HttpHooks(),
            "gemini-4-hydrogen",
            [ChatMessageUser(content="hi")],
            [],
            "auto",
            GenerateConfig(extra_body={"agent_config": {"type": "deep-research"}}),
            model_info=flex_api,
            interactions_store=False,
            background=None,
            service_tier="flex",
            streaming=False,
        )

    with pytest.raises(ValueError, match="generation_config must be a mapping"):
        await generate_interactions(
            fake_client,
            HttpHooks(),
            "gemini-4-hydrogen",
            [ChatMessageUser(content="hi")],
            [],
            "auto",
            GenerateConfig(extra_body={"generation_config": "invalid"}),
            model_info=flex_api,
            interactions_store=False,
            background=None,
            service_tier="flex",
            streaming=False,
        )


@pytest.mark.anyio
@skip_if_trio
async def test_zero_quota_in_body_only_and_classify_zero_quota_code() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    cls = classify_interactions_error_code(
        "quota_exceeded", "Quota exceeded for metric, limit: 0"
    )
    assert cls.retryable is False
    assert cls.rate_limit is False

    req = httpx.Request(
        "POST", "https://generativelanguage.googleapis.com/v1beta/interactions"
    )
    resp = httpx.Response(429, request=req)
    rl_err = interactions_errors.RateLimitError(
        "Too Many Requests",
        response=resp,
        body={
            "error": {"message": "Quota exceeded for GenerateRequestsPerDay, limit: 0"}
        },
    )
    fake_client = MagicMock()
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(side_effect=rl_err)
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    res, _ = await generate_interactions(
        fake_client,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="hi")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert isinstance(res, RuntimeError)


@pytest.mark.anyio
@skip_if_trio
async def test_stream_poll_handoff_all_hop_merge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.0,),
    )
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )

    async def _run(events: list[dict[str, Any]], polled: dict[str, Any]) -> Any:
        async def _gen() -> AsyncIterator[dict[str, Any]]:
            for ev in events:
                yield ev

        fake_client = MagicMock()
        fake_client._api_client._async_httpx_client = None
        fake_client.aio.interactions.create = AsyncMock(return_value=_gen())
        fake_client.aio.interactions.get = AsyncMock(return_value=polled)
        out, _ = await generate_interactions(
            fake_client,
            HttpHooks(),
            "gemini-4-hydrogen",
            [ChatMessageUser(content="go")],
            [],
            "auto",
            GenerateConfig(),
            model_info=api,
            interactions_store=True,
            background=True,
            service_tier=None,
            streaming=True,
        )
        assert not isinstance(out, Exception)
        return out

    def _txt(s: str) -> dict[str, Any]:
        return {"type": "model_output", "content": [{"type": "text", "text": s}]}

    # (a) Polled hop 2 omits usage -> hop 1 usage preserved.
    out_a = await _run(
        [
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "i1",
                    "status": "requires_continuation",
                    "continuation_token": "t2",
                    "steps": [_txt("S1")],
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 50},
                },
            },
            {
                "event_type": "interaction.status_update",
                "interaction_id": "i2",
                "status": "in_progress",
            },
        ],
        {"id": "i2", "status": "completed", "steps": [_txt("S2")], "usage": None},
    )
    assert out_a.completion == "S1S2"
    assert out_a.usage is not None
    assert out_a.usage.input_tokens == 100 and out_a.usage.output_tokens == 50
    assert out_a.metadata is not None
    assert out_a.metadata["continuation_ids"] == ["i1", "i2"]

    # (b) Hop 2 completed in_progress with usage=None -> polling i2 replaces S2 without duplicating it.
    out_b = await _run(
        [
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "i1",
                    "status": "requires_continuation",
                    "continuation_token": "t2",
                    "steps": [_txt("S1")],
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 50},
                },
            },
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "i2",
                    "status": "in_progress",
                    "steps": [_txt("S2")],
                },
            },
        ],
        {
            "id": "i2",
            "status": "completed",
            "steps": [_txt("S2"), _txt("S3")],
            "usage": {"total_input_tokens": 200, "total_output_tokens": 30},
        },
    )
    assert out_b.completion == "S1S2S3"
    assert out_b.usage is not None
    assert out_b.usage.input_tokens == 300 and out_b.usage.output_tokens == 80
    assert out_b.input_context_tokens == 100

    # (c) Hop 2 completed in_progress with usage -> polling i2 keeps hop 1 and replaces hop 2.
    out_c = await _run(
        [
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "i1",
                    "status": "requires_continuation",
                    "continuation_token": "t2",
                    "steps": [_txt("S1")],
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 50},
                },
            },
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "i2",
                    "status": "in_progress",
                    "steps": [_txt("S2")],
                    "usage": {"total_input_tokens": 150, "total_output_tokens": 20},
                },
            },
        ],
        {
            "id": "i2",
            "status": "completed",
            "steps": [_txt("S2"), _txt("S3")],
            "usage": {"total_input_tokens": 150, "total_output_tokens": 40},
        },
    )
    assert out_c.completion == "S1S2S3"
    assert out_c.usage is not None
    assert out_c.usage.input_tokens == 250 and out_c.usage.output_tokens == 90
    assert out_c.input_context_tokens == 100

    # (d) Single-hop in_progress followed by final poll with tool_use tokens uses final poll context.
    out_d = await _run(
        [
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "id": "i1",
                    "status": "in_progress",
                    "steps": [],
                    "usage": {"total_input_tokens": 100},
                },
            }
        ],
        {
            "id": "i1",
            "status": "completed",
            "steps": [_txt("done")],
            "usage": {
                "total_input_tokens": 100,
                "total_tool_use_tokens": 500,
                "total_output_tokens": 10,
            },
        },
    )
    assert out_d.input_context_tokens == 600


@pytest.mark.anyio
@skip_if_trio
async def test_stream_progress_repeated_token_image_annotation_and_midstream_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers._google_interactions_stream import (
        merge_usage_dicts,
    )
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    # 1. Multi-hop stream progress passes per-hop tokens (not accumulated_usage).
    progress_calls: list[int | None] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers._google_interactions_stream.report_model_stream_progress",
        lambda tokens=None: progress_calls.append(tokens),
    )
    acc = InteractionsStreamAccumulator()
    for hid, tok, out_tok in (("h1", "t1", 100), ("h2", "t2", 50), ("h3", None, 50)):
        inter_obj: dict[str, Any] = {
            "id": hid,
            "status": "requires_continuation" if tok else "completed",
            "usage": {"total_input_tokens": 10, "total_output_tokens": out_tok},
        }
        if tok:
            inter_obj["continuation_token"] = tok
        await acc.process_event(
            {"event_type": "interaction.completed", "interaction": inter_obj}
        )
    assert [t for t in progress_calls if t is not None] == [100, 50, 50]

    # 2. Repeated continuation_token yields terminal max_tokens instead of None (stream_incomplete).
    acc_rep = InteractionsStreamAccumulator(current_hop_start_token="tok_same")
    await acc_rep.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "h_rep",
                "status": "requires_continuation",
                "continuation_token": "tok_same",
                "steps": [
                    {"type": "model_output", "content": [{"type": "text", "text": "p"}]}
                ],
            },
        }
    )
    rep_term = acc_rep.finalize_on_eof()
    assert rep_term is not None and rep_term["status"] == "requires_continuation"

    # 3. image_annotation_delta attaches to trailing image and preserves model_output without step.start.
    acc_img = InteractionsStreamAccumulator()
    await acc_img.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "image_annotation_delta", "annotations": [{"a": 1}]},
        }
    )
    await acc_img.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "image", "mime_type": "image/png", "data": "abc"},
        }
    )
    await acc_img.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "image_annotation_delta", "annotations": [{"a": 2}]},
        }
    )
    await acc_img.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "text", "text": "caption"},
        }
    )
    await acc_img.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {"id": "h_img", "status": "completed"},
        }
    )
    assert acc_img.terminal_interaction is not None
    img_step = acc_img.terminal_interaction["steps"][0]
    assert img_step["type"] == "model_output"
    assert "annotations" not in img_step
    assert img_step["content"][0]["annotations"] == [{"a": 2}]
    assert img_step["content"][1]["text"] == "caption"

    # 4. merge_usage_dicts strips initial_input_tokens when unmeasured, drops partial total_tokens, preserves extra on None.
    unmeas = merge_usage_dicts(
        None,
        {"total_input_tokens": 250, "initial_input_tokens": 250},
        first_hop_measured=False,
    )
    assert unmeas is not None and "initial_input_tokens" not in unmeas
    partial_tot = merge_usage_dicts(
        {
            "total_input_tokens": 100,
            "total_output_tokens": 50,
            "total_tokens": 150,
            "extra_field": "keep",
        },
        {"total_input_tokens": 200, "total_output_tokens": 30, "extra_field": None},
    )
    assert partial_tot is not None
    assert "total_tokens" not in partial_tot
    assert partial_tot["extra_field"] == "keep"

    # 5. Error-less status_update(failed) at EOF is retryable; non-checkpoint restart clears latest_status_error.
    acc_fail = InteractionsStreamAccumulator()
    await acc_fail.process_event(
        {
            "event_type": "interaction.status_update",
            "interaction_id": "f1",
            "status": "failed",
        }
    )
    with pytest.raises(GoogleInteractionsError) as exc_info:
        acc_fail.finalize_on_eof()
    assert exc_info.value.retryable is True

    # 6. Mid-stream cancellation of background+streaming cancels the created remote job.
    created_event = anyio.Event()

    async def _slow_stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "event_type": "interaction.created",
            "interaction": {"id": "bg_mid", "status": "in_progress"},
        }
        created_event.set()
        await anyio.sleep_forever()

    fake_client = MagicMock()
    fake_client._api_client._async_httpx_client = None
    fake_client.aio.interactions.create = AsyncMock(return_value=_slow_stream())
    fake_client.aio.interactions.cancel = AsyncMock(return_value=None)
    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    async with anyio.create_task_group() as tg:

        async def _call() -> None:
            await generate_interactions(
                fake_client,
                HttpHooks(),
                "gemini-4-hydrogen",
                [ChatMessageUser(content="hi")],
                [],
                "auto",
                GenerateConfig(),
                model_info=api,
                interactions_store=True,
                background=True,
                service_tier=None,
                streaming=True,
            )

        tg.start_soon(_call)
        await created_event.wait()
        tg.cancel_scope.cancel()
    fake_client.aio.interactions.cancel.assert_awaited_once_with("bg_mid")


@pytest.mark.anyio
@skip_if_trio
async def test_rejection_billing_retries_timeout_and_non_sticky_routing() -> None:
    from inspect_ai.model._providers.google_interactions import (
        _BackgroundPollTimeoutError,
        _check_failed_interaction,
        _collect_error_billing,
        _is_retryable_poll_error,
    )

    # All-zero top-level usage falls back to reported errors[0].usage.
    out_zero = _check_failed_interaction(
        {
            "status": "failed",
            "steps": [],
            "usage": {"total_input_tokens": 0, "total_output_tokens": 0},
            "errors": [
                {
                    "code": "safety",
                    "message": "blocked",
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 20},
                }
            ],
        },
        "gemini-4-hydrogen",
    )
    assert out_zero is not None and out_zero.usage is not None
    assert out_zero.usage.input_tokens == 100
    assert out_zero._rejection is False

    # Empty announced model_output step is delivered (not a rejection); agent_max_token_limit is never a rejection.
    out_step = _check_failed_interaction(
        {
            "status": "failed",
            "steps": [{"type": "model_output", "content": []}],
            "errors": [{"code": "safety", "message": "blocked"}],
        },
        "gemini-4-hydrogen",
    )
    assert out_step is not None and out_step._rejection is False

    out_max = _check_failed_interaction(
        {
            "status": "failed",
            "steps": [],
            "errors": [{"code": "agent_max_token_limit", "message": "limit"}],
        },
        "gemini-4-hydrogen",
    )
    assert out_max is not None
    assert out_max.stop_reason == "max_tokens"
    assert out_max._rejection is False

    # Step-level model_output.error is also inspected when top-level errors is absent.
    out_step_err = _check_failed_interaction(
        {
            "status": "failed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [],
                    "error": {"code": "safety", "message": "blocked"},
                }
            ],
        },
        "gemini-4-hydrogen",
    )
    assert out_step_err is not None and out_step_err.stop_reason == "content_filter"

    # All-zero checkpoint usage gives input_context_tokens=None; user_input/system_input are not delivered.
    acc_zero = InteractionsStreamAccumulator()
    await acc_zero.process_event(
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "system_input"},
        }
    )
    await acc_zero.process_event(
        {
            "event_type": "interaction.status_update",
            "interaction_id": "z1",
            "status": "in_progress",
            "continuation_token": "ck",
            "usage": {"total_input_tokens": 0, "total_output_tokens": 0},
        }
    )
    b_zero = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 200}}},
        partial_interaction=None,
        accumulator=acc_zero,
        is_continuation=True,
    )
    assert b_zero.input_context_tokens is None

    # Unary partial_interaction input_ctx does not add err_usage.total_tool_use_tokens.
    b_partial = _collect_error_billing(
        {"error": {"usage": {"total_input_tokens": 50, "total_tool_use_tokens": 40}}},
        partial_interaction={
            "id": "p1",
            "steps": [{"type": "user_input"}],
            "usage": {"total_input_tokens": 100, "total_tool_use_tokens": 10},
        },
        accumulator=None,
        is_continuation=True,
    )
    assert b_partial.input_context_tokens == 110

    # ContinuationInterruptedError wrapping ValueError is non-retryable; _BackgroundPollTimeoutError is non-retryable TimeoutError.
    cont_val = ContinuationInterruptedError("wrapped")
    cont_val.__cause__ = ValueError("bad input")
    assert should_retry_interactions_error(cont_val) == RetryDecision.no()

    bg_to = _BackgroundPollTimeoutError("expired", interaction_id="bg_1")
    assert isinstance(bg_to, TimeoutError)
    auto_api = GoogleGenAIAPI("gemini-4-hydrogen", base_url=None, api_key="test-key")
    assert auto_api.should_retry(bg_to) == RetryDecision.no()

    # Zero-quota 429 is not retried during background polling.
    req = httpx.Request(
        "GET", "https://generativelanguage.googleapis.com/v1beta/interactions/bg_1"
    )
    rl_zero = interactions_errors.RateLimitError(
        "Quota exceeded, limit: 0",
        response=httpx.Response(429, request=req),
        body={},
    )
    assert _is_retryable_poll_error(rl_zero) is False

    # Always-Interactions model rejects empty safety_settings at __init__.
    with pytest.raises(ValueError, match="non-empty"):
        GoogleGenAIAPI(
            "gemini-4-hydrogen",
            base_url=None,
            api_key="test-key",
            interactions_api=True,
            safety_settings={"harassment": "   "},
        )

    # Interactions client leaves scalar http_options.timeout unset so 60s connect timeout is kept.
    iapi = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    opts = iapi._http_options(GenerateConfig())
    async with iapi._managed_client(opts, for_interactions=True) as client:
        assert opts.timeout is None
        assert client._api_client._async_httpx_client is not None
        assert client._api_client._async_httpx_client.timeout.connect == 60.0
        assert client._api_client._async_httpx_client.follow_redirects is False


@pytest.mark.anyio
@skip_if_trio
async def test_agent_auto_stream_poll_heartbeat_restart_replay_and_served_model_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google_interactions import generate_interactions
    from inspect_ai.model._providers.util.hooks import HttpHooks

    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )

    # 1. Agent requests skip implicit auto-streaming when streaming=None.
    monkeypatch.setattr("inspect_ai.model._stream.model_stream_requested", lambda: True)
    fake_agent = MagicMock()
    fake_agent._api_client._async_httpx_client = None
    fake_agent.aio.interactions.create = AsyncMock(
        return_value=_make_interaction(interaction_id="ag_1", text="agent ok")
    )
    ag_out, _ = await generate_interactions(
        fake_agent,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="go")],
        [],
        "auto",
        GenerateConfig(
            extra_body={"agent": "deep-research-pro"},
            extra_headers={"X-IRID": "caller-dup", "X-Keep": "1"},
        ),
        model_info=api,
        interactions_store=None,
        background=None,
        service_tier=None,
        streaming=None,
    )
    assert not isinstance(ag_out, Exception) and ag_out.completion == "agent ok"
    _, ag_kwargs = fake_agent.aio.interactions.create.call_args
    assert "stream" not in ag_kwargs
    irid_keys = [k for k in ag_kwargs["extra_headers"] if k.lower() == "x-irid"]
    assert irid_keys == ["x-irid"]
    assert ag_kwargs["extra_headers"]["X-Keep"] == "1"

    # 2. Explicit streaming + background handoff calls report_model_stream_progress() during polling.
    progress_count = 0

    def _bump(_tokens: int | None = None) -> None:
        nonlocal progress_count
        progress_count += 1

    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions.report_model_stream_progress",
        _bump,
    )
    monkeypatch.setattr(
        "inspect_ai.model._providers.google_interactions._POLL_SCHEDULE_SECONDS",
        (0.03,),
    )

    async def _eof_in_progress() -> AsyncIterator[dict[str, Any]]:
        yield {
            "event_type": "interaction.created",
            "interaction": {"id": "bg_hb", "status": "in_progress"},
        }

    fake_hb = MagicMock()
    fake_hb._api_client._async_httpx_client = None
    fake_hb.aio.interactions.create = AsyncMock(return_value=_eof_in_progress())
    fake_hb.aio.interactions.get = AsyncMock(
        return_value=_make_interaction(interaction_id="bg_hb", text="done")
    )
    hb_out, _ = await generate_interactions(
        fake_hb,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="go")],
        [],
        "auto",
        GenerateConfig(stream_idle_timeout=1),
        model_info=api,
        interactions_store=True,
        background=True,
        service_tier=None,
        streaming=True,
    )
    assert not isinstance(hb_out, Exception) and hb_out.completion == "done"
    assert progress_count >= 1

    # 3. Non-checkpoint stream restart clears latest_status_error and replays committed hop 1.
    replayed_deltas: list[Any] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers._google_interactions_stream.model_stream_requested",
        lambda: True,
    )
    monkeypatch.setattr(
        "inspect_ai.model._providers._google_interactions_stream.report_model_stream_delta",
        AsyncMock(side_effect=lambda ev: replayed_deltas.append(ev)),
    )
    monkeypatch.setattr(
        "inspect_ai.model._providers._google_interactions_stream.report_model_stream_restart",
        AsyncMock(),
    )
    acc_rs = InteractionsStreamAccumulator()
    await acc_rs.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {
                "id": "r1",
                "status": "requires_continuation",
                "continuation_token": "t2",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "kept"}],
                    }
                ],
                "usage": {"total_input_tokens": 10, "total_output_tokens": 5},
            },
        }
    )
    await acc_rs.process_event(
        {"event_type": "step.start", "index": 0, "step": {"type": "model_output"}}
    )
    acc_rs.latest_status_error = {"code": "internal", "message": "stale"}
    await acc_rs.process_event(
        {"event_type": "interaction.created", "interaction": {"id": "r2"}}
    )
    assert acc_rs.latest_status_error is None
    assert any(getattr(ev, "text", None) == "kept" for ev in replayed_deltas)

    # 4. Deeply nested JSON in streamed function call args avoids RecursionError.
    acc_deep = InteractionsStreamAccumulator()
    await acc_deep.process_event(
        {
            "event_type": "step.start",
            "index": 0,
            "step": {"type": "function_call", "id": "d1", "name": "fn"},
        }
    )
    await acc_deep.process_event(
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {
                "type": "arguments",
                "arguments": '{"a":' * 1500 + "1" + "}" * 1500,
            },
        }
    )
    await acc_deep.process_event(
        {
            "event_type": "interaction.completed",
            "interaction": {"id": "d_int", "status": "requires_action"},
        }
    )
    assert acc_deep.terminal_interaction is not None

    # 5. Converted HTTP 400 after partial_interaction preserves serving model and response_id.
    req = httpx.Request(
        "POST", "https://generativelanguage.googleapis.com/v1beta/interactions"
    )
    bad = interactions_errors.BadRequestError(
        "blocked",
        response=httpx.Response(400, request=req),
        body={"error": {"code": "safety", "message": "blocked"}},
    )
    cont = ContinuationInterruptedError(
        "interrupted",
        partial_interaction={
            "id": "int_served",
            "model": "gemini-4-hydrogen-001",
            "steps": [],
            "usage": {"total_input_tokens": 25, "total_output_tokens": 4},
        },
    )
    cont.__cause__ = bad
    fake_400 = MagicMock()
    fake_400._api_client._async_httpx_client = None
    fake_400.aio.interactions.create = AsyncMock(side_effect=cont)
    out_400, _ = await generate_interactions(
        fake_400,
        HttpHooks(),
        "gemini-4-hydrogen",
        [ChatMessageUser(content="go")],
        [],
        "auto",
        GenerateConfig(),
        model_info=api,
        interactions_store=False,
        background=None,
        service_tier=None,
        streaming=False,
    )
    assert not isinstance(out_400, Exception)
    assert out_400.model == "gemini-4-hydrogen-001"
    assert out_400.response_id == "int_served"
    assert out_400._rejection is False


@skip_if_trio
async def test_interactions_extra_body_alignment_with_google_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """continuation_token, cased Inspect-owned keys, and mcp_server tools stay blocked."""
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._providers.google import _google_config_extra_body
    from inspect_ai.model._providers.google_interactions import (
        _DIRECT_CREATE_EXTRA_BODY_KEYS,
        _split_extra_body,
    )

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    assert "continuation_token" not in _DIRECT_CREATE_EXTRA_BODY_KEYS

    split = _split_extra_body(
        {
            "Tools": [{"type": "google_search"}],
            "systemInstruction": "override",
            "responseFormat": {"type": "text"},
            "continuationToken": "tok_1",
            "continuation_token": "tok_2",
            "cached_content": "cachedContents/abc",
            "custom_flag": True,
        }
    )
    assert split.direct == {"cached_content": "cachedContents/abc"}
    assert split.passthrough == {"custom_flag": True}

    for bad in (
        {"tools": [{"type": "mcp_server", "url": "https://mcp.example.com"}]},
        {"Tools": [{"Type": "mcp_server", "url": "https://mcp.example.com"}]},
    ):
        with pytest.raises(ValueError, match="remote MCP servers") as exc_info:
            _google_config_extra_body(GenerateConfig(extra_body=bad))
        assert "interactions_api=True" in str(exc_info.value)

    api = GoogleGenAIAPI(
        "gemini-4-hydrogen", base_url=None, api_key="test-key", interactions_api=True
    )
    with pytest.raises(ValueError, match="continuation_token"):
        await api.generate(
            [ChatMessageUser(content="hi")],
            [],
            "auto",
            GenerateConfig(extra_body={"continuation_token": "tok_1"}),
        )


@skip_if_trio
async def test_interactions_chained_not_found_adds_diagnostic_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initial 404 on a chained call fails fast with a note; other 404s stay bare."""
    from inspect_ai.model._chat_message import ChatMessageUser

    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_USE_ADC", raising=False)
    not_found_body = {
        "error": {"message": "Requested entity was not found.", "code": "not_found"}
    }

    # 1. Explicit previous_interaction_id: fails fast (1 request) with note.
    explicit_transport = _StubTransport([_json_response(not_found_body, 404)])
    _patch_default_async_client(monkeypatch, explicit_transport)
    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        with pytest.raises(interactions_errors.NotFoundError) as explicit_exc:
            await model.generate(
                "follow up",
                config=GenerateConfig(
                    extra_body={"previous_interaction_id": "int_gone"}
                ),
            )
    assert len(explicit_transport.requests) == 1
    assert any(
        "previous_interaction_id='int_gone'" in note and "may have expired" in note
        for note in getattr(explicit_exc.value, "__notes__", ())
    )

    # 2. Auto-chained turn 2: fails fast (no full-replay retry) with note.
    auto_transport = _StubTransport(
        [
            _json_response(_make_interaction(interaction_id="int_t1", text="hi")),
            _json_response(not_found_body, 404),
        ]
    )
    _patch_default_async_client(monkeypatch, auto_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        interactions_store=True,
        memoize=False,
    ) as model:
        first_user = ChatMessageUser(content="hello")
        turn1 = await model.generate([first_user])
        with pytest.raises(interactions_errors.NotFoundError) as auto_exc:
            await model.generate(
                [first_user, turn1.message, ChatMessageUser(content="next")]
            )
    assert len(auto_transport.requests) == 2
    assert auto_transport.bodies[1] is not None
    assert auto_transport.bodies[1].get("previous_interaction_id") == "int_t1"
    assert any(
        "previous_interaction_id='int_t1'" in note and "may have expired" in note
        for note in getattr(auto_exc.value, "__notes__", ())
    )

    # 3. Unchained 404: no diagnostic note.
    plain_transport = _StubTransport([_json_response(not_found_body, 404)])
    _patch_default_async_client(monkeypatch, plain_transport)
    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        with pytest.raises(interactions_errors.NotFoundError) as plain_exc:
            await model.generate("hello")
    assert not getattr(plain_exc.value, "__notes__", ())

    # 4. Background poll 404 on a chained call: no previous_interaction_id note.
    poll_transport = _StubTransport(
        [
            _json_response(
                _make_interaction(interaction_id="int_bg", status="in_progress")
            ),
            _json_response(not_found_body, 404),
        ]
    )
    _patch_default_async_client(monkeypatch, poll_transport)
    async with get_model(
        "google/gemini-4-hydrogen",
        interactions_api=True,
        background=True,
        memoize=False,
    ) as model:
        with pytest.raises(interactions_errors.NotFoundError) as poll_exc:
            await model.generate(
                "follow up",
                config=GenerateConfig(
                    extra_body={"previous_interaction_id": "int_prev"}
                ),
            )
    assert not getattr(poll_exc.value, "__notes__", ())

    # 5. Continuation-hop 404 on a chained call: no previous_interaction_id note.
    cont_transport = _StubTransport(
        [
            _json_response(
                _make_interaction(
                    interaction_id="int_h1",
                    status="requires_continuation",
                    continuation_token="tok_next",
                )
            ),
            _json_response(not_found_body, 404),
        ]
    )
    _patch_default_async_client(monkeypatch, cont_transport)
    async with get_model(
        "google/gemini-4-hydrogen", interactions_api=True, memoize=False
    ) as model:
        with pytest.raises(ContinuationInterruptedError) as cont_exc:
            await model.generate(
                "follow up",
                config=GenerateConfig(
                    extra_body={"previous_interaction_id": "int_prev"}
                ),
            )
    assert not getattr(cont_exc.value, "__notes__", ())
