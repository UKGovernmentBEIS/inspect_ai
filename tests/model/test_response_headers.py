"""The model layer keeps the headers of each attempt's latest HTTP response."""

import base64
import json
import os
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import anyio
import httpx
import httpx2
import pytest
from google.genai.errors import ClientError, ServerError
from tenacity import RetryError

import inspect_ai.log._samples as samples_module
import inspect_ai.model._model as model_module
from inspect_ai._util._async import current_async_backend
from inspect_ai.event._model import ModelEvent
from inspect_ai.model import GenerateConfig, Model, get_model
from inspect_ai.model._model import ModelGenerateError
from inspect_ai.model._model_call import ModelRequestId
from inspect_ai.model._response_headers import (
    ResponseHeaders,
    track_response_headers,
)

_ANTHROPIC_EVENTS: list[dict[str, Any]] = [
    {
        "type": "message_start",
        "message": {
            "id": "test",
            "type": "message",
            "role": "assistant",
            "model": "test-model",
            "content": [],
            "stop_reason": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    },
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "ok"},
    },
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 1},
    },
    {"type": "message_stop"},
]

_OPENAI_COMPLETION = {
    "id": "test",
    "object": "chat.completion",
    "created": 0,
    "model": "test-model",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "ok"},
        }
    ],
}

Reply = Callable[[str], httpx2.Response]


_ANTHROPIC_THINKING: list[dict[str, Any]] = [
    {
        "type": "content_block_start",
        "index": 1,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    },
    {
        "type": "content_block_delta",
        "index": 1,
        "delta": {"type": "thinking_delta", "thinking": "Let me think."},
    },
    {
        "type": "content_block_delta",
        "index": 1,
        "delta": {"type": "signature_delta", "signature": "sig"},
    },
    {"type": "content_block_stop", "index": 1},
]


def _anthropic_reply(served_by: str, thinking: bool = False) -> httpx2.Response:
    # the Anthropic provider streams
    events = _ANTHROPIC_EVENTS
    if thinking:
        events = [*events[:4], *_ANTHROPIC_THINKING, *events[4:]]
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream", "X-Served-By": served_by},
        text="".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
        ),
    )


def _openai_reply(served_by: str) -> httpx2.Response:
    return httpx2.Response(
        200, headers={"X-Served-By": served_by}, json=_OPENAI_COMPLETION
    )


def _mistral_reply(served_by: str) -> httpx2.Response:
    return httpx2.Response(
        200,
        headers={"X-Served-By": served_by},
        json={
            "object": "conversation.response",
            "conversation_id": "conv_test",
            "outputs": [
                {
                    "object": "entry",
                    "type": "message.output",
                    "id": "msg_test",
                    "role": "assistant",
                    "content": "ok",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def _openai_background(status: str, served_by: str) -> httpx2.Response:
    output = [
        {
            "type": "message",
            "id": "msg_test",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
        }
    ]
    return httpx2.Response(
        200,
        headers={"X-Served-By": served_by},
        json={
            "id": "resp_test",
            "object": "response",
            "created_at": 0,
            "status": status,
            "model": "test-model",
            "output": output if status == "completed" else [],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        },
    )


class _CutShort(httpx2.AsyncByteStream):
    """A body the connection closes part-way through."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"id": "te'
        raise httpx2.ReadError("the connection closed part-way through the body")


class _CutShortHttpx(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"id": "te'
        raise httpx.ReadError("the connection closed part-way through the body")


def _cut_short_reply(served_by: str) -> httpx2.Response:
    return httpx2.Response(200, headers={"X-Served-By": served_by}, stream=_CutShort())


def _failure(status: int, served_by: str) -> httpx2.Response:
    return httpx2.Response(
        status,
        # an SDK that retries waits only as long as it is told to
        headers={"X-Served-By": served_by, "Retry-After-Ms": "1"},
        json={"type": "error", "error": {"type": "api_error", "message": "no"}},
    )


_PROVIDERS = {
    "anthropic": (
        "anthropic/claude-sonnet-4-6",
        "https://example.com",
        _anthropic_reply,
    ),
    "openai": ("openai/gpt-4o", "https://example.com/v1", _openai_reply),
    "openai-compatible": (
        "openai-api/example/test-model",
        "https://example.com/v1",
        _openai_reply,
    ),
    "groq": ("groq/test-model", "https://example.com", _openai_reply),
    "mistral": ("mistral/test-model", "https://example.com", _mistral_reply),
}


def _providers(*ids: str) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        ("name", "base_url", "reply"), [_PROVIDERS[id] for id in ids], ids=ids
    )


PROVIDERS = _providers(*_PROVIDERS)

# the Mistral SDK doesn't retry a response unless it is configured to
SDK_RETRYING_PROVIDERS = _providers("anthropic", "openai", "openai-compatible", "groq")

# the Groq provider returns a status error instead of raising it, and the model
# layer then doesn't make a second attempt
RETRIED_PROVIDERS = _providers("anthropic", "openai", "openai-compatible", "mistral")

# statuses the SDKs retry themselves
SDK_RETRIED = pytest.mark.parametrize("status", [429, 503])


def _model(
    name: str,
    base_url: str,
    *responses: httpx2.Response | Exception,
    max_retries: int = 0,
    response_hook: Callable[[Any], Any] | None = None,
    **model_args: Any,
) -> Model:
    script = list(responses)
    # a hook of the caller's own, already on the client it hands over
    caller_hooks = {"response": [response_hook]} if response_hook else None

    async def respond(request: httpx2.Request) -> httpx2.Response:
        await anyio.sleep(0)
        response = script.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def respond_httpx(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(0)
        response = script.pop(0)
        if isinstance(response, Exception):
            raise httpx.ConnectError(str(response))
        if isinstance(response.stream, _CutShort):
            return httpx.Response(
                response.status_code,
                headers=dict(response.headers),
                stream=_CutShortHttpx(),
            )
        return httpx.Response(
            response.status_code,
            headers=dict(response.headers),
            content=response.content,
        )

    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond), event_hooks=caller_hooks
    )
    client_args: dict[str, Any]
    if name.startswith("groq/"):
        # the Groq SDK is built on httpx, the others on httpx2
        client_args = {
            "http_client": httpx.AsyncClient(
                transport=httpx.MockTransport(respond_httpx),
                event_hooks=caller_hooks,
            ),
            "max_retries": max_retries,
        }
    elif name.startswith("mistral/"):
        if current_async_backend() == "trio":
            pytest.skip("the Mistral SDK needs an asyncio event loop")
        client_args = {"async_client": client}
    else:
        client_args = {"http_client": client, "max_retries": max_retries}

    return get_model(
        name,
        api_key="key",
        base_url=base_url,
        memoize=False,
        **client_args,
        **model_args,
    )


def _background_model(*responses: httpx2.Response, max_retries: int = 0) -> Model:
    return _model(
        "openai/gpt-4o",
        "https://example.com/v1",
        *responses,
        max_retries=max_retries,
        responses_api=True,
        background=True,
    )


@pytest.fixture
def no_polling_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "inspect_ai.model._providers.openai_responses.anyio.sleep", AsyncMock()
    )


_caller: ContextVar[str] = ContextVar("_caller", default="")


@pytest.fixture
def attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[str, ResponseHeaders]]]:
    """What the model layer keeps for each attempt, in order, with who called."""
    kept: list[tuple[str, ResponseHeaders]] = []

    def tracking(headers: ResponseHeaders) -> AbstractContextManager[None]:
        kept.append((_caller.get(), headers))
        return track_response_headers(headers)

    monkeypatch.setattr(model_module, "track_response_headers", tracking)
    yield kept


def _served_by(headers: ResponseHeaders) -> str | None:
    return (headers.latest or {}).get("x-served-by")


@PROVIDERS
async def test_headers_of_a_reply_are_kept(
    attempts: list[tuple[str, ResponseHeaders]], name: str, base_url: str, reply: Reply
) -> None:
    await _model(name, base_url, reply("gateway-1")).generate("hello")

    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]


@PROVIDERS
async def test_headers_of_a_failed_call_are_kept(
    attempts: list[tuple[str, ResponseHeaders]], name: str, base_url: str, reply: Reply
) -> None:
    model = _model(name, base_url, _failure(400, "gateway-1"))

    with pytest.raises(Exception):
        await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]


@RETRIED_PROVIDERS
async def test_each_attempt_keeps_only_its_own_headers(
    attempts: list[tuple[str, ResponseHeaders]], name: str, base_url: str, reply: Reply
) -> None:
    model = _model(name, base_url, _failure(503, "first"), reply("second"))

    await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert [_served_by(headers) for _, headers in attempts] == ["first", "second"]


@SDK_RETRYING_PROVIDERS
@SDK_RETRIED
async def test_latest_response_of_an_attempt_wins(
    attempts: list[tuple[str, ResponseHeaders]],
    name: str,
    base_url: str,
    reply: Reply,
    status: int,
) -> None:
    # the SDK retries the failure itself, inside one attempt
    model = _model(
        name, base_url, _failure(status, "first"), reply("second"), max_retries=1
    )

    await model.generate("hello")

    assert [_served_by(headers) for _, headers in attempts] == ["second"]


@SDK_RETRYING_PROVIDERS
@SDK_RETRIED
async def test_latest_response_is_kept_when_the_sdks_retry_gets_none(
    attempts: list[tuple[str, ResponseHeaders]],
    name: str,
    base_url: str,
    reply: Reply,
    status: int,
) -> None:
    model = _model(
        name,
        base_url,
        _failure(status, "first"),
        httpx2.ConnectError("no route"),
        max_retries=1,
    )

    with pytest.raises(Exception, match="APIConnectionError"):
        await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert [_served_by(headers) for _, headers in attempts] == ["first"]


# a caller can hand over a client with hooks of its own, which run in the order
# they were added and may read the body or raise
@PROVIDERS
async def test_headers_are_kept_when_the_callers_own_hook_raises(
    attempts: list[tuple[str, ResponseHeaders]], name: str, base_url: str, reply: Reply
) -> None:
    async def raising(response: Any) -> None:
        raise RuntimeError("the caller's hook")

    model = _model(name, base_url, reply("gateway-1"), response_hook=raising)

    with pytest.raises(Exception):
        await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]


@PROVIDERS
async def test_headers_are_kept_when_the_callers_own_hook_cannot_read_the_body(
    attempts: list[tuple[str, ResponseHeaders]], name: str, base_url: str, reply: Reply
) -> None:
    async def reading(response: Any) -> None:
        await response.aread()

    model = _model(name, base_url, _cut_short_reply("gateway-1"), response_hook=reading)

    with pytest.raises(Exception):
        await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]


@PROVIDERS
async def test_concurrent_calls_keep_their_own_headers(
    attempts: list[tuple[str, ResponseHeaders]], name: str, base_url: str, reply: Reply
) -> None:
    # built here rather than in the tasks, so that a skip isn't wrapped in the
    # task group's exception group
    models = {caller: _model(name, base_url, reply(caller)) for caller in "abc"}

    async def call(caller: str) -> None:
        _caller.set(caller)
        await models[caller].generate("hello")

    async with anyio.create_task_group() as tg:
        for caller in ("a", "b", "c"):
            tg.start_soon(call, caller)

    assert sorted((caller, _served_by(headers)) for caller, headers in attempts) == [
        ("a", "a"),
        ("b", "b"),
        ("c", "c"),
    ]


async def test_side_request_does_not_replace_the_replys_headers(
    attempts: list[tuple[str, ResponseHeaders]],
) -> None:
    # the Anthropic provider counts a thinking block's tokens with a request
    # of its own when the reply doesn't report them
    asked: list[str] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.path)
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(
                200, headers={"X-Served-By": "side"}, json={"input_tokens": 3}
            )
        return _anthropic_reply("reply", thinking=True)

    model = get_model(
        "anthropic/claude-sonnet-4-6",
        api_key="key",
        base_url="https://example.com",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        max_retries=0,
        memoize=False,
    )

    await model.generate("hello")

    assert [path.rsplit("/", 1)[-1] for path in asked] == ["messages", "count_tokens"]
    assert [_served_by(headers) for _, headers in attempts] == ["reply"]


async def test_background_call_keeps_the_headers_of_the_poll_that_completed_it(
    attempts: list[tuple[str, ResponseHeaders]],
    no_polling_delay: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_http_retry = MagicMock()
    monkeypatch.setattr(
        "inspect_ai.model._providers.util.hooks.report_http_retry", report_http_retry
    )
    model = _background_model(
        _openai_background("queued", "submit"),
        _openai_background("in_progress", "poll-1"),
        _openai_background("completed", "poll-2"),
    )

    output = await model.generate("hello")

    assert output.completion == "ok"
    assert [_served_by(headers) for _, headers in attempts] == ["poll-2"]
    # a poll is not a retry
    report_http_retry.assert_not_called()


async def test_background_call_keeps_the_headers_of_the_poll_that_failed_it(
    attempts: list[tuple[str, ResponseHeaders]], no_polling_delay: None
) -> None:
    model = _background_model(
        _openai_background("queued", "submit"), _failure(500, "poll")
    )

    with pytest.raises(Exception):
        await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert [_served_by(headers) for _, headers in attempts] == ["poll"]


@SDK_RETRIED
async def test_background_call_keeps_the_headers_of_the_poll_an_sdk_retry_completed(
    attempts: list[tuple[str, ResponseHeaders]],
    no_polling_delay: None,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    report_http_retry = MagicMock()
    monkeypatch.setattr(
        "inspect_ai.model._providers.util.hooks.report_http_retry", report_http_retry
    )
    model = _background_model(
        _openai_background("queued", "submit"),
        _failure(status, "poll-1"),
        _openai_background("completed", "poll-2"),
        max_retries=1,
    )

    output = await model.generate("hello")

    assert output.completion == "ok"
    assert [_served_by(headers) for _, headers in attempts] == ["poll-2"]
    # a poll is not a retry, nor is the SDK's retry of one
    report_http_retry.assert_not_called()


@SDK_RETRIED
async def test_background_call_keeps_the_headers_of_a_poll_the_sdk_retried(
    attempts: list[tuple[str, ResponseHeaders]],
    no_polling_delay: None,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    report_http_retry = MagicMock()
    monkeypatch.setattr(
        "inspect_ai.model._providers.util.hooks.report_http_retry", report_http_retry
    )
    # the SDK retries the poll's failure itself, and never gets another response
    script = [_openai_background("queued", "submit"), _failure(status, "poll")]

    async def respond(request: httpx2.Request) -> httpx2.Response:
        await anyio.sleep(0)
        if not script:
            raise httpx2.ConnectError("no route", request=request)
        return script.pop(0)

    model = get_model(
        "openai/gpt-4o",
        api_key="key",
        base_url="https://example.com/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        max_retries=1,
        memoize=False,
        responses_api=True,
        background=True,
    )

    with pytest.raises(Exception, match="APIConnectionError"):
        await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert [_served_by(headers) for _, headers in attempts] == ["poll"]
    # a poll is not a retry, nor is the SDK's retry of one
    report_http_retry.assert_not_called()


async def test_background_call_cancelled_in_the_sdks_backoff_keeps_the_polls_headers(
    attempts: list[tuple[str, ResponseHeaders]], monkeypatch: pytest.MonkeyPatch
) -> None:
    retry_after = 30
    backing_off = anyio.Event()

    async def sleep(delay: float) -> None:
        # the SDK waits out the 429's Retry-After before it retries the poll
        if delay == retry_after:
            backing_off.set()
            await anyio.sleep_forever()

    monkeypatch.setattr(
        "inspect_ai.model._providers.openai_responses.anyio.sleep", sleep
    )
    script = [
        _openai_background("queued", "submit"),
        httpx2.Response(
            429,
            headers={"X-Served-By": "poll", "Retry-After": str(retry_after)},
            json={"error": {"type": "rate_limit_error", "message": "slow down"}},
        ),
        _openai_background("cancelled", "cancel"),
    ]
    asked: list[str] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        asked.append(f"{request.method} {request.url.path}")
        return script.pop(0)

    model = get_model(
        "openai/gpt-4o",
        api_key="key",
        base_url="https://example.com/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        max_retries=1,
        memoize=False,
        responses_api=True,
        background=True,
    )

    async with anyio.create_task_group() as tg:
        tg.start_soon(model.generate, "hello")
        # fail, don't hang, if the SDK stops waiting the way this test expects
        with anyio.fail_after(10):
            await backing_off.wait()
        tg.cancel_scope.cancel()

    # the provider tells OpenAI to stop the work; that reply is not the call's
    assert asked == [
        "POST /v1/responses",
        "GET /v1/responses/resp_test",
        "POST /v1/responses/resp_test/cancel",
    ]
    assert [_served_by(headers) for _, headers in attempts] == ["poll"]


@dataclass
class _GoogleReply:
    status: int
    headers: dict[str, str]
    body: bytes
    content_type: str = "application/json"


class _GoogleScriptedServer:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self._lock = threading.Lock()
        self.script: list[_GoogleReply] = []
        self.responder: Callable[[dict[str, Any]], _GoogleReply] | None = None

    def next_reply(self, body: dict[str, Any]) -> _GoogleReply:
        if self.responder is not None:
            return self.responder(body)
        with self._lock:
            return self.script.pop(0)


def _google_json_reply(
    served_by: str,
    request_id: str,
    *,
    text: str = "ok",
    finish_reason: str = "STOP",
    continuation_token: bytes | None = None,
) -> _GoogleReply:
    candidate: dict[str, Any] = {
        "content": {"role": "model", "parts": [{"text": text}]},
        "finishReason": finish_reason,
    }
    if continuation_token is not None:
        candidate["continuationToken"] = base64.b64encode(continuation_token).decode(
            "ascii"
        )
    return _GoogleReply(
        200,
        {"X-Served-By": served_by, "X-Request-Id": request_id},
        json.dumps({"candidates": [candidate]}).encode(),
    )


def _google_sse_reply(
    served_by: str,
    request_id: str,
    events: list[dict[str, Any]],
) -> _GoogleReply:
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    return _GoogleReply(
        200,
        {"X-Served-By": served_by, "X-Request-Id": request_id},
        body,
        content_type="text/event-stream",
    )


def _google_chunk_event(
    text: str,
    *,
    finish_reason: str | None = None,
    continuation_token: bytes | None = None,
) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "index": 0,
        "content": {"role": "model", "parts": [{"text": text}]},
    }
    if finish_reason is not None:
        candidate["finishReason"] = finish_reason
    if continuation_token is not None:
        candidate["continuationToken"] = base64.b64encode(continuation_token).decode(
            "ascii"
        )
    return {"candidates": [candidate]}


def _google_error_reply(
    status: int, served_by: str, request_id: str, message: str = "no"
) -> _GoogleReply:
    error_status = "UNAVAILABLE" if status == 503 else "INVALID_ARGUMENT"
    headers = {"X-Served-By": served_by, "X-Request-Id": request_id}
    return _GoogleReply(
        status,
        headers,
        json.dumps(
            {"error": {"code": status, "message": message, "status": error_status}}
        ).encode(),
    )


@pytest.fixture
def model_events(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[str, ModelEvent]]]:
    """ModelEvent objects tracked for each attempt, in order, with who called."""
    kept: list[tuple[str, ModelEvent]] = []
    real_track = samples_module.track_active_model_event

    def tracking(event: ModelEvent) -> AbstractContextManager[Any]:
        kept.append((_caller.get(), event))
        return real_track(event)

    monkeypatch.setattr(samples_module, "track_active_model_event", tracking)
    yield kept


@pytest.fixture
def google_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_GoogleScriptedServer]:
    """A local Gemini Developer API endpoint serving scripted replies."""
    state = _GoogleScriptedServer("")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw) if raw else {}
            reply = state.next_reply(body)
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply.body)
            self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    for var in ("NO_PROXY", "no_proxy"):
        hosts = [h for h in os.environ.get(var, "").split(",") if h]
        for host in ("127.0.0.1", "localhost"):
            if host not in hosts:
                hosts.append(host)
        monkeypatch.setenv(var, ",".join(hosts))
    for var in (
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_API_VERSION",
        "GEMINI_API_KEY",
        "GOOGLE_USE_ADC",
    ):
        monkeypatch.delenv(var, raising=False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _google_model(base_url: str, *, streaming: bool) -> Model:
    return get_model(
        "google/gemini-2.5-flash",
        api_key="test-key",
        base_url=base_url,
        streaming=streaming,
        memoize=False,
    )


@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "streamed"])
async def test_google_headers_and_request_id_of_a_reply_are_kept(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
    streaming: bool,
) -> None:
    if streaming:
        google_server.script.append(
            _google_sse_reply(
                "gateway-1",
                "req-1",
                [
                    _google_chunk_event("part1"),
                    _google_chunk_event("part2"),
                    _google_chunk_event("part3", finish_reason="STOP"),
                ],
            )
        )
    else:
        google_server.script.append(
            _google_json_reply("gateway-1", "req-1", text="part1part2part3")
        )

    output = await _google_model(google_server.base_url, streaming=streaming).generate(
        "hello"
    )

    assert output.completion == "part1part2part3"
    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]
    assert [event.request_ids for _, event in model_events] == [
        [ModelRequestId(id="req-1", header="x-request-id", status=200)]
    ]


@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "streamed"])
async def test_google_headers_and_request_id_of_a_client_error_are_kept(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
    streaming: bool,
) -> None:
    google_server.script.append(_google_error_reply(400, "gateway-1", "req-1"))

    with pytest.raises(ModelGenerateError) as exc_info:
        await _google_model(google_server.base_url, streaming=streaming).generate(
            "hello", config=GenerateConfig(max_retries=0)
        )

    assert isinstance(exc_info.value.__cause__, ClientError)
    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]
    assert [event.request_ids for _, event in model_events] == [
        [ModelRequestId(id="req-1", header="x-request-id", status=400)]
    ]


@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "streamed"])
async def test_google_headers_and_request_id_of_a_server_error_are_kept(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
    streaming: bool,
) -> None:
    google_server.script.append(_google_error_reply(503, "gateway-1", "req-1"))

    with pytest.raises(RetryError) as exc_info:
        await _google_model(google_server.base_url, streaming=streaming).generate(
            "hello", config=GenerateConfig(max_retries=0)
        )

    assert isinstance(exc_info.value.__cause__, ServerError)
    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]
    assert [event.request_ids for _, event in model_events] == [
        [ModelRequestId(id="req-1", header="x-request-id", status=503)]
    ]


@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "streamed"])
async def test_google_each_attempt_keeps_only_its_own_headers_and_request_id(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
    streaming: bool,
) -> None:
    google_server.script.extend(
        [
            _google_error_reply(503, "first", "req-1"),
            _google_sse_reply(
                "second",
                "req-2",
                [_google_chunk_event("ok", finish_reason="STOP")],
            )
            if streaming
            else _google_json_reply("second", "req-2", text="ok"),
        ]
    )

    output = await _google_model(google_server.base_url, streaming=streaming).generate(
        "hello", config=GenerateConfig(max_retries=1)
    )

    assert output.completion == "ok"
    assert [_served_by(headers) for _, headers in attempts] == ["first", "second"]
    assert [event.request_ids for _, event in model_events] == [
        [ModelRequestId(id="req-1", header="x-request-id", status=503)],
        [ModelRequestId(id="req-2", header="x-request-id", status=200)],
    ]


async def test_google_mid_stream_error_as_first_event_keeps_http_200_headers(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
) -> None:
    google_server.script.append(
        _google_sse_reply(
            "gateway-1",
            "req-1",
            [{"error": {"code": 503, "message": "boom", "status": "UNAVAILABLE"}}],
        )
    )

    with pytest.raises(RetryError) as exc_info:
        await _google_model(google_server.base_url, streaming=True).generate(
            "hello", config=GenerateConfig(max_retries=0)
        )

    assert isinstance(exc_info.value.__cause__, ServerError)
    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]
    assert [event.request_ids for _, event in model_events] == [
        [ModelRequestId(id="req-1", header="x-request-id", status=200)]
    ]


async def test_google_mid_stream_error_after_chunk_keeps_single_http_200_record(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
) -> None:
    google_server.script.append(
        _google_sse_reply(
            "gateway-1",
            "req-1",
            [
                _google_chunk_event("part1"),
                {"error": {"code": 503, "message": "boom", "status": "UNAVAILABLE"}},
            ],
        )
    )

    with pytest.raises(RetryError) as exc_info:
        await _google_model(google_server.base_url, streaming=True).generate(
            "hello", config=GenerateConfig(max_retries=0)
        )

    assert isinstance(exc_info.value.__cause__, ServerError)
    assert [_served_by(headers) for _, headers in attempts] == ["gateway-1"]
    assert [event.request_ids for _, event in model_events] == [
        [ModelRequestId(id="req-1", header="x-request-id", status=200)]
    ]


@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "streamed"])
async def test_google_continuation_keeps_latest_leg_headers_and_all_request_ids(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
    streaming: bool,
) -> None:
    if streaming:
        google_server.script.extend(
            [
                _google_sse_reply(
                    "leg-1",
                    "req-1",
                    [
                        _google_chunk_event("part"),
                        _google_chunk_event(
                            "1",
                            finish_reason="CONTINUATION",
                            continuation_token=b"tok-1",
                        ),
                    ],
                ),
                _google_sse_reply(
                    "leg-2",
                    "req-2",
                    [
                        _google_chunk_event("part"),
                        _google_chunk_event("2", finish_reason="STOP"),
                    ],
                ),
            ]
        )
    else:
        google_server.script.extend(
            [
                _google_json_reply(
                    "leg-1",
                    "req-1",
                    text="part1",
                    finish_reason="CONTINUATION",
                    continuation_token=b"tok-1",
                ),
                _google_json_reply(
                    "leg-2",
                    "req-2",
                    text="part2",
                    finish_reason="STOP",
                ),
            ]
        )

    output = await _google_model(google_server.base_url, streaming=streaming).generate(
        "hello"
    )

    assert output.completion == "part1part2"
    assert [_served_by(headers) for _, headers in attempts] == ["leg-2"]
    assert [event.request_ids for _, event in model_events] == [
        [
            ModelRequestId(id="req-1", header="x-request-id", status=200),
            ModelRequestId(id="req-2", header="x-request-id", status=200),
        ]
    ]


@pytest.mark.parametrize("streaming", [False, True], ids=["plain", "streamed"])
async def test_google_concurrent_calls_keep_their_own_headers_and_request_ids(
    attempts: list[tuple[str, ResponseHeaders]],
    model_events: list[tuple[str, ModelEvent]],
    google_server: _GoogleScriptedServer,
    streaming: bool,
) -> None:
    def respond(body: dict[str, Any]) -> _GoogleReply:
        caller = body["contents"][0]["parts"][0]["text"]
        if streaming:
            return _google_sse_reply(
                caller,
                f"req-{caller}",
                [
                    _google_chunk_event(caller),
                    _google_chunk_event("!", finish_reason="STOP"),
                ],
            )
        return _google_json_reply(caller, f"req-{caller}", text=f"{caller}!")

    google_server.responder = respond
    models = {
        caller: _google_model(google_server.base_url, streaming=streaming)
        for caller in "abc"
    }

    async def call(caller: str) -> None:
        _caller.set(caller)
        output = await models[caller].generate(caller)
        assert output.completion == f"{caller}!"

    async with anyio.create_task_group() as tg:
        for caller in ("a", "b", "c"):
            tg.start_soon(call, caller)

    assert sorted((caller, _served_by(headers)) for caller, headers in attempts) == [
        ("a", "a"),
        ("b", "b"),
        ("c", "c"),
    ]
    assert sorted((caller, event.request_ids) for caller, event in model_events) == [
        ("a", [ModelRequestId(id="req-a", header="x-request-id", status=200)]),
        ("b", [ModelRequestId(id="req-b", header="x-request-id", status=200)]),
        ("c", [ModelRequestId(id="req-c", header="x-request-id", status=200)]),
    ]
