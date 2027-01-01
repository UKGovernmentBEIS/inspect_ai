"""Capture recorded fixtures from a live API. Run by hand with a provider key.

From the `tests` directory:

    uv run python -m model.provider_suite.capture openai-chat ok streamed

The request is one of the suite's fixed prompts, sent through the provider's
SDK with its retries off (Google's goes to its REST endpoint over httpx, since
its SDK does not hand back the raw response; xAI's goes through the SDK's
gRPC stub, which hands back the status and metadata). Only response headers on the
wire's allowlist are kept, no request header is stored, and the payload is
stored as it arrived once the transport's content encoding is removed. See
README.md.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from .fixtures import (
    CASE_MODES,
    FIXTURES_DIR,
    WIRES,
    Fixture,
    Mode,
    Response,
    _google_chunks,
)
from .runner import PROMPT

MAX_TOKENS_PROMPT = "Count from 1 to 50, separated by spaces."
TOOL_CALLS_PROMPT = "Use the get_weather tool to look up the weather in Paris."
MAX_TOKENS = 10
RESPONSES_MAX_TOKENS = 16
"""The Responses API's smallest `max_output_tokens`."""

CAPTURABLE = (
    "ok",
    "max_tokens",
    "model_length",
    "bad_request",
    "schema_enforcement_failed",
    "tool_calls",
)

BAD_REQUEST_WIRES = ("xai-grpc",)
"""Wires whose capture produces a bad request on request (an out-of-range
temperature). Other wires' bad requests come from incidents or documentation."""

TOOL_CALLS_WIRES = ("google-genai",)
"""Wires whose capture sends a tool for the model to call."""

BAD_TEMPERATURE = 5.0

SCHEMA_WIRES = ("anthropic-messages",)
"""Wires with a stop reason for output that does not match the schema."""

UNSATISFIABLE_SCHEMA = {
    "type": "object",
    "properties": {"next": {"$ref": "#"}},
    "required": ["next"],
    "additionalProperties": False,
}
"""Anthropic's documented schema for producing `schema_enforcement_failed`:
each object must hold another one, so no JSON matches."""


def _messages(case: str, context_tokens: int) -> list[dict[str, str]]:
    if case in ("ok", "bad_request", "schema_enforcement_failed"):
        return [{"role": "user", "content": PROMPT}]
    if case == "max_tokens":
        return [{"role": "user", "content": MAX_TOKENS_PROMPT}]
    if case == "tool_calls":
        return [{"role": "user", "content": TOOL_CALLS_PROMPT}]
    # about one token per repeated word; past the model's context window
    return [{"role": "user", "content": "hello " * context_tokens}]


def _payload(text: str) -> dict[str, Any]:
    try:
        body = json.loads(text)
    except ValueError:
        return {"text": text}
    return {"body": body} if isinstance(body, dict) else {"text": text}


def _decoded(content: bytes) -> str:
    """The payload as text, decoded strictly as the SDKs decode it."""
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as ex:
        raise ValueError(f"the response is not valid UTF-8: {ex}") from ex


class _SSEDecoder(Protocol):
    def iter_bytes(self, iterator: Iterator[bytes]) -> Iterator[Any]: ...


def _events(decoder: _SSEDecoder, content: bytes) -> list[dict[str, Any]]:
    """The events of a stream, split by the wire's own SDK decoder.

    A stream that ends inside an event loses that event, as it does in the
    SDK. An event whose data is a JSON string is refused: stored as a
    string, it would be served without its quotes.
    """
    _decoded(content)
    events: list[dict[str, Any]] = []
    for sse in decoder.iter_bytes(iter([content])):
        try:
            value: Any = json.loads(sse.data)
        except ValueError:
            value = sse.data
        if isinstance(value, str) and value != sse.data:
            raise ValueError(f"an event whose data is a JSON string: {sse.data}")
        event: dict[str, Any] = {"data": value}
        if sse.event is not None:
            event = {"event": sse.event, **event}
        events.append(event)
    return events


def _aws_events(content: bytes) -> list[dict[str, Any]]:
    """The messages of an AWS event stream, split by botocore's own parser.

    A stream that ends inside a message loses that message, as it does in
    botocore. Only `event` and `exception` messages with a JSON object
    payload are stored; any other message is refused.
    """
    from botocore.eventstream import EventStreamBuffer

    buffer = EventStreamBuffer()
    buffer.add_data(content)
    events: list[dict[str, Any]] = []
    for message in buffer:
        # botocore's stubs type the parsed headers as an int
        headers: dict[str, Any] = vars(message)["headers"]
        message_type = headers.get(":message-type")
        if message_type not in ("event", "exception"):
            raise ValueError(f"an event-stream message of type {message_type!r}")
        name = headers[":event-type" if message_type == "event" else ":exception-type"]
        data = json.loads(_decoded(message.payload))
        if not isinstance(data, dict):
            raise ValueError(f"an event-stream payload that is not an object: {data}")
        events.append({"event": name, "message_type": message_type, "data": data})
    return events


def _response(
    wire: str,
    status: int,
    headers: Any,
    content: bytes,
    decoder: _SSEDecoder | None = None,
) -> dict[str, Any]:
    """The fixture response; `decoder` splits an SSE stream into events."""
    payload = (
        {"events": _events(decoder, content)}
        if decoder is not None
        else _payload(_decoded(content))
    )
    return {"status": status, "headers": _kept_headers(wire, headers), **payload}


def _kept_headers(wire: str, headers: Any) -> dict[str, str]:
    """The response headers on the wire's allowlist."""
    allowed = WIRES[wire].allowed_headers
    return {k.lower(): v for k, v in headers.items() if k.lower() in allowed}


def capture_openai_chat(
    case: str, mode: Mode, model: str, base_url: str | None, context_tokens: int
) -> tuple[dict[str, Any], str]:
    import openai
    from openai._streaming import SSEDecoder

    client = openai.OpenAI(base_url=base_url, max_retries=0)
    request: dict[str, Any] = {
        "model": model,
        "messages": _messages(case, context_tokens),
    }
    if case == "max_tokens":
        request["max_tokens"] = MAX_TOKENS
    if mode == "streamed":
        request["stream"] = True
        request["stream_options"] = {"include_usage": True}
    try:
        if mode == "streamed":
            with client.chat.completions.with_streaming_response.create(
                **request
            ) as raw:
                response = _response(
                    "openai-chat",
                    raw.status_code,
                    raw.headers,
                    raw.http_response.read(),
                    SSEDecoder(),
                )
        else:
            raw = client.chat.completions.with_raw_response.create(**request)
            response = _response(
                "openai-chat",
                raw.status_code,
                raw.headers,
                raw.http_response.content,
            )
    except openai.APIStatusError as ex:
        response = _response(
            "openai-chat",
            ex.status_code,
            ex.response.headers,
            ex.response.content,
        )
    return response, f"openai {openai.__version__}"


def capture_anthropic_messages(
    case: str, mode: Mode, model: str, base_url: str | None, context_tokens: int
) -> tuple[dict[str, Any], str]:
    import anthropic
    from anthropic._streaming import SSEDecoder

    client = anthropic.Anthropic(base_url=base_url, max_retries=0)
    request: dict[str, Any] = {
        "model": model,
        "messages": _messages(case, context_tokens),
        "max_tokens": MAX_TOKENS if case == "max_tokens" else 256,
    }
    if case == "schema_enforcement_failed":
        # a smaller limit can stop the response first
        request["max_tokens"] = 2048
        request["output_config"] = {
            "format": {"type": "json_schema", "schema": UNSATISFIABLE_SCHEMA}
        }
    try:
        if mode == "streamed":
            with client.messages.with_streaming_response.create(
                **request, stream=True
            ) as raw:
                response = _response(
                    "anthropic-messages",
                    raw.status_code,
                    raw.headers,
                    raw.http_response.read(),
                    SSEDecoder(),
                )
        else:
            raw = client.messages.with_raw_response.create(**request)
            response = _response(
                "anthropic-messages",
                raw.status_code,
                raw.headers,
                raw.http_response.content,
            )
    except anthropic.APIStatusError as ex:
        response = _response(
            "anthropic-messages",
            ex.status_code,
            ex.response.headers,
            ex.response.content,
        )
    return response, f"anthropic {anthropic.__version__}"


def capture_openai_responses(
    case: str, mode: Mode, model: str, base_url: str | None, context_tokens: int
) -> tuple[dict[str, Any], str]:
    import openai
    from openai._streaming import SSEDecoder

    client = openai.OpenAI(base_url=base_url, max_retries=0)
    request: dict[str, Any] = {
        "model": model,
        "input": _messages(case, context_tokens),
        "store": False,
    }
    if case == "max_tokens":
        request["max_output_tokens"] = RESPONSES_MAX_TOKENS
    try:
        if mode == "streamed":
            with client.responses.with_streaming_response.create(
                **request, stream=True
            ) as raw:
                response = _response(
                    "openai-responses",
                    raw.status_code,
                    raw.headers,
                    raw.http_response.read(),
                    SSEDecoder(),
                )
        else:
            raw = client.responses.with_raw_response.create(**request)
            response = _response(
                "openai-responses",
                raw.status_code,
                raw.headers,
                raw.http_response.content,
            )
    except openai.APIStatusError as ex:
        response = _response(
            "openai-responses",
            ex.status_code,
            ex.response.headers,
            ex.response.content,
        )
    return response, f"openai {openai.__version__}"


class _GenaiSSE(NamedTuple):
    event: str | None
    data: str


class _GenaiSSEDecoder:
    """Splits a stream as google-genai does; its events carry no name."""

    def iter_bytes(self, iterator: Iterator[bytes]) -> Iterator[_GenaiSSE]:
        import httpx
        from google.genai._api_client import HttpResponse

        response = httpx.Response(200, content=b"".join(iterator))
        for data in HttpResponse({}, response)._iter_response_stream():
            yield _GenaiSSE(None, data)


GOOGLE_BASE_URL = "https://generativelanguage.googleapis.com"


def capture_google_genai(
    case: str, mode: Mode, model: str, base_url: str | None, context_tokens: int
) -> tuple[dict[str, Any], str]:
    import httpx
    from google.genai import __version__ as genai_version

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("set GOOGLE_API_KEY to capture from the Gemini API")
    request: dict[str, Any] = {
        "contents": [
            {"role": "user", "parts": [{"text": m["content"]}]}
            for m in _messages(case, context_tokens)
        ]
    }
    if case == "max_tokens":
        # with its default thinking, the model spends the budget on thoughts
        request["generationConfig"] = {
            "maxOutputTokens": MAX_TOKENS,
            "thinkingConfig": {"thinkingLevel": "low"},
        }
    elif case == "tool_calls":
        get_weather = {
            "name": "get_weather",
            "description": "Get the current weather in a city.",
            "parameters": {
                "type": "OBJECT",
                "properties": {"city": {"type": "STRING"}},
                "required": ["city"],
            },
        }
        request["tools"] = [{"functionDeclarations": [get_weather]}]
    method = "streamGenerateContent" if mode == "streamed" else "generateContent"
    url = f"{base_url or GOOGLE_BASE_URL}/v1beta/models/{model}:{method}"
    with httpx.Client(timeout=120) as client:
        raw = client.post(
            url,
            params={"alt": "sse"} if mode == "streamed" else None,
            headers={"x-goog-api-key": api_key},
            json=request,
        )
    streamed = mode == "streamed" and raw.status_code == 200
    response = _response(
        "google-genai",
        raw.status_code,
        raw.headers,
        raw.content,
        _GenaiSSEDecoder() if streamed else None,
    )
    return response, f"google-genai {genai_version}"


def capture_bedrock_converse(
    case: str, mode: Mode, model: str, base_url: str | None, context_tokens: int
) -> tuple[dict[str, Any], str]:
    import botocore
    import botocore.session
    from botocore.config import Config
    from botocore.exceptions import ClientError

    # typed as Any: botocore's stubs have no generated operation methods
    client: Any = botocore.session.get_session().create_client(
        "bedrock-runtime",
        endpoint_url=base_url,
        config=Config(retries={"total_max_attempts": 1}),
    )
    http_responses: list[Any] = []
    client.meta.events.register(
        "after-call.bedrock-runtime",
        lambda http_response, **kwargs: http_responses.append(http_response),
    )
    request: dict[str, Any] = {
        "modelId": model,
        "messages": [
            {"role": m["role"], "content": [{"text": m["content"]}]}
            for m in _messages(case, context_tokens)
        ],
    }
    if case == "max_tokens":
        request["inferenceConfig"] = {"maxTokens": MAX_TOKENS}
    try:
        if mode == "streamed":
            client.converse_stream(**request)
        else:
            client.converse(**request)
    except ClientError:
        pass
    (raw,) = http_responses
    if mode == "streamed" and raw.status_code == 200:
        # botocore leaves a stream's body unread until it is iterated
        response = {
            "status": raw.status_code,
            "headers": _kept_headers("bedrock-converse", raw.headers),
            "events": _aws_events(raw.raw.read()),
        }
    else:
        response = _response(
            "bedrock-converse", raw.status_code, raw.headers, raw.content
        )
    return response, f"botocore {botocore.__version__}"


def capture_xai_grpc(
    case: str, mode: Mode, model: str, base_url: str | None, context_tokens: int
) -> tuple[dict[str, Any], str]:
    import importlib

    import grpc
    from google.protobuf.json_format import MessageToDict

    # xai_sdk ships no type stubs
    xai_sdk: Any = importlib.import_module("xai_sdk")
    user = importlib.import_module("xai_sdk.chat").user

    client = xai_sdk.Client(
        api_host=base_url or "api.x.ai",
        # the SDK's own retries off
        channel_options=[("grpc.enable_retries", 0)],
        use_insecure_channel=base_url is not None and base_url.startswith("127.0.0.1:"),
    )
    options: dict[str, Any] = {}
    if case == "max_tokens":
        options["max_tokens"] = MAX_TOKENS
    elif case == "bad_request":
        options["temperature"] = BAD_TEMPERATURE
    chat = client.chat.create(
        model=model,
        messages=[user(m["content"]) for m in _messages(case, context_tokens)],
        **options,
    )
    # the SDK's chat object builds the request; the stub hands back the call
    request = chat._make_request(1)
    stub = chat._stub
    payload: dict[str, Any] = {}
    try:
        if mode == "streamed":
            call = stub.GetCompletionChunk(request)
            chunks = []
            try:
                for chunk in call:
                    chunks.append(MessageToDict(chunk))
            finally:
                payload["chunks"] = chunks
        else:
            message, call = stub.GetCompletion.with_call(request)
            payload["message"] = MessageToDict(message)
    except grpc.RpcError as ex:
        call = ex
    code = call.code()
    if code != grpc.StatusCode.OK:
        payload["status"] = code.name
        payload["details"] = call.details() or ""
    trailers = _kept_headers("xai-grpc", dict(call.trailing_metadata() or ()))
    if trailers:
        payload["trailers"] = trailers
    if payload.get("chunks") == [] and code != grpc.StatusCode.OK:
        del payload["chunks"]
    response = {
        "status": 200,
        "headers": _kept_headers("xai-grpc", dict(call.initial_metadata() or ())),
        "grpc": payload,
    }
    client.close()
    return response, f"xai-sdk {xai_sdk.__version__}"


def _openai_context_length(response: Response) -> bool:
    error = (response.body or {}).get("error")
    return isinstance(error, dict) and error.get("code") == "context_length_exceeded"


def _anthropic_context_length(response: Response) -> bool:
    error = (response.body or {}).get("error")
    return (
        isinstance(error, dict)
        and error.get("type") == "invalid_request_error"
        and str(error.get("message", "")).startswith("prompt is too long")
    )


def _google_context_length(response: Response) -> bool:
    error = (response.body or {}).get("error")
    return (
        isinstance(error, dict)
        and error.get("status") == "INVALID_ARGUMENT"
        and "exceeds the maximum number of tokens" in str(error.get("message", ""))
    )


def _bedrock_context_length(response: Response) -> bool:
    error_type = response.headers.get("x-amzn-errortype", "")
    message = str((response.body or {}).get("message", "")).lower()
    return error_type.startswith("ValidationException") and (
        "too long" in message
        or "too many input tokens" in message
        # input plus max_tokens over Claude's window
        or "exceed context limit" in message
        # input over Nova's window
        or "input tokens exceeded" in message
    )


def _xai_context_length(response: Response) -> bool:
    payload = response.grpc
    return (
        payload is not None
        and payload.status == "INVALID_ARGUMENT"
        and any(
            marker in payload.details.lower()
            for marker in ("input_too_large", "prompt length")
        )
    )


CONTEXT_LENGTH_ERRORS = {
    "openai-chat": _openai_context_length,
    "openai-responses": _openai_context_length,
    "anthropic-messages": _anthropic_context_length,
    "google-genai": _google_context_length,
    "bedrock-converse": _bedrock_context_length,
    "xai-grpc": _xai_context_length,
}
"""Whether a response is the wire's rejection of a prompt that is too long."""


def _google_calls_tool(response: Response) -> bool:
    """Whether the first candidate calls a function, in the body or any chunk."""
    return any(
        "functionCall" in part
        for chunk in _google_chunks(response)
        for candidate in (chunk.get("candidates") or [])[:1]
        for part in (candidate.get("content") or {}).get("parts") or []
    )


STOP_REASONS = {
    ("openai-chat", "ok"): "stop",
    ("openai-chat", "max_tokens"): "length",
    ("openai-responses", "ok"): "completed",
    ("openai-responses", "max_tokens"): "max_output_tokens",
    ("anthropic-messages", "ok"): "end_turn",
    ("anthropic-messages", "max_tokens"): "max_tokens",
    ("anthropic-messages", "schema_enforcement_failed"): "schema_enforcement_failed",
    ("google-genai", "ok"): "STOP",
    ("google-genai", "max_tokens"): "MAX_TOKENS",
    ("google-genai", "tool_calls"): "STOP",
    ("bedrock-converse", "ok"): "end_turn",
    ("bedrock-converse", "max_tokens"): "max_tokens",
    ("xai-grpc", "ok"): "REASON_STOP",
    ("xai-grpc", "max_tokens"): "REASON_MAX_LEN",
}
"""The wire stop reason a capture that succeeds with HTTP 200 must end with."""

CAPTURES = {
    "openai-chat": capture_openai_chat,
    "openai-responses": capture_openai_responses,
    "anthropic-messages": capture_anthropic_messages,
    "google-genai": capture_google_genai,
    "bedrock-converse": capture_bedrock_converse,
    "xai-grpc": capture_xai_grpc,
}

DEFAULT_MODELS = {
    "openai-chat": "gpt-4.1",
    "openai-responses": "gpt-4.1",
    "anthropic-messages": "claude-sonnet-4-6",
    "google-genai": "gemini-3.8-flash",
    "bedrock-converse": "amazon.nova-pro-v1:0",
    "xai-grpc": "grok-4.3",
}


def _check_case(wire: str, case: str, fixture: Fixture) -> None:
    """Refuse a response that is not the case the capture asked for."""
    payload = fixture.response.grpc
    status = fixture.response.status if payload is None else f"gRPC {payload.status}"
    # a 400 (on gRPC, INVALID_ARGUMENT) reaches the SDK's error path, as the
    # scenario needs
    rejected = status == 400 or status == "gRPC INVALID_ARGUMENT"
    if case == "model_length":
        if not rejected or not CONTEXT_LENGTH_ERRORS[wire](fixture.response):
            raise RuntimeError(
                f"a model_length capture got {_status_text(status)}, not a "
                "rejection of a prompt that is too long; nothing was written"
            )
        return
    if case == "bad_request":
        if not rejected or CONTEXT_LENGTH_ERRORS[wire](fixture.response):
            raise RuntimeError(
                f"a bad_request capture got {_status_text(status)}, not a "
                "rejected request; nothing was written"
            )
        return
    if status not in (200, "gRPC OK"):
        raise RuntimeError(
            f"a {case} capture got {_status_text(status)}; nothing was written"
        )
    stop_reason = WIRES[wire].stop_reason(fixture)
    if stop_reason != STOP_REASONS[(wire, case)]:
        raise RuntimeError(
            f"a {case} capture ended with {stop_reason!r}, not "
            f"{STOP_REASONS[(wire, case)]!r}; nothing was written"
        )
    if case == "tool_calls":
        if not _google_calls_tool(fixture.response):
            raise RuntimeError(
                "a tool_calls capture calls no tool; nothing was written"
            )
    elif case != "schema_enforcement_failed" and not WIRES[wire].text(fixture):
        raise RuntimeError(f"a {case} capture has no text; nothing was written")
    if WIRES[wire].usage(fixture) is None:
        raise RuntimeError(f"a {case} capture reports no usage; nothing was written")


def _status_text(status: int | str) -> str:
    return f"HTTP {status}" if isinstance(status, int) else status


def capture(
    wire: str,
    case: str,
    mode: Mode,
    model: str | None = None,
    base_url: str | None = None,
    context_tokens: int = 1_100_000,
    directory: Path = FIXTURES_DIR,
    today: date | None = None,
) -> Path:
    """Capture one fixture and write it to `directory/<wire>/`."""
    if (
        case not in CAPTURABLE
        or (case == "bad_request" and wire not in BAD_REQUEST_WIRES)
        or (case == "schema_enforcement_failed" and wire not in SCHEMA_WIRES)
        or (case == "tool_calls" and wire not in TOOL_CALLS_WIRES)
    ):
        raise ValueError(f"case {case!r} is not captured on request for {wire}")
    if mode not in CASE_MODES[case]:
        raise ValueError(f"no scenario runs a {case} fixture in mode {mode!r}")
    model = model or DEFAULT_MODELS[wire]
    response, sdk_version = CAPTURES[wire](case, mode, model, base_url, context_tokens)
    fixture = {
        "wire": wire,
        "case": case,
        "mode": mode,
        "source": {
            "kind": "recorded",
            "date": (today or datetime.now(UTC).date()).isoformat(),
            "model": model,
            "sdk_version": sdk_version,
        },
        "response": response,
    }
    # refuse what the suite would refuse, before anything is written
    _check_case(wire, case, Fixture.model_validate(fixture))
    text = json.dumps(fixture, indent=2, ensure_ascii=False) + "\n"
    try:
        content = text.encode("utf-8")
    except UnicodeEncodeError as ex:
        raise ValueError(
            f"the response cannot be stored as UTF-8 ({ex}); nothing was written"
        ) from ex
    path = directory / wire / f"{case}.recorded.{mode}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("wire", choices=sorted(CAPTURES))
    parser.add_argument("case", choices=CAPTURABLE)
    parser.add_argument("mode", choices=["streamed", "non_streamed"])
    parser.add_argument("--model", help="model to capture from")
    parser.add_argument("--base-url", help="API address (default: the SDK's)")
    parser.add_argument(
        "--context-tokens",
        type=int,
        default=1_100_000,
        help="prompt size for model_length, above the model's context window",
    )
    args = parser.parse_args()
    path = capture(
        args.wire,
        args.case,
        args.mode,
        model=args.model,
        base_url=args.base_url,
        context_tokens=args.context_tokens,
    )
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
