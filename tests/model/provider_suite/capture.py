"""Capture recorded fixtures from a live API. Run by hand with a provider key.

From the `tests` directory:

    uv run python -m model.provider_suite.capture openai-chat ok streamed

The request is one of the suite's fixed prompts, sent through the provider's
SDK with its retries off. Only response headers on the wire's allowlist are
kept, no request header is stored, and the payload is stored as it arrived
once the transport's content encoding is removed. See README.md.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

from .fixtures import CASE_MODES, FIXTURES_DIR, WIRES, Fixture, Mode, Response
from .runner import PROMPT

MAX_TOKENS_PROMPT = "Count from 1 to 50, separated by spaces."
MAX_TOKENS = 10

CAPTURABLE = ("ok", "max_tokens", "model_length")


def _messages(case: str, context_tokens: int) -> list[dict[str, str]]:
    if case == "ok":
        return [{"role": "user", "content": PROMPT}]
    if case == "max_tokens":
        return [{"role": "user", "content": MAX_TOKENS_PROMPT}]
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


def _response(
    wire: str,
    status: int,
    headers: Any,
    content: bytes,
    decoder: _SSEDecoder | None = None,
) -> dict[str, Any]:
    """The fixture response; `decoder` splits a stream into events."""
    allowed = WIRES[wire].allowed_headers
    kept = {k.lower(): v for k, v in headers.items() if k.lower() in allowed}
    payload = (
        {"events": _events(decoder, content)}
        if decoder is not None
        else _payload(_decoded(content))
    )
    return {"status": status, "headers": kept, **payload}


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


CONTEXT_LENGTH_ERRORS = {
    "openai-chat": _openai_context_length,
    "anthropic-messages": _anthropic_context_length,
}
"""Whether a response is the wire's rejection of a prompt that is too long."""

STOP_REASONS = {
    ("openai-chat", "ok"): "stop",
    ("openai-chat", "max_tokens"): "length",
    ("anthropic-messages", "ok"): "end_turn",
    ("anthropic-messages", "max_tokens"): "max_tokens",
}
"""The wire stop reason an `ok` or `max_tokens` capture must end with."""

CAPTURES = {
    "openai-chat": capture_openai_chat,
    "anthropic-messages": capture_anthropic_messages,
}

DEFAULT_MODELS = {
    "openai-chat": "gpt-4.1",
    "anthropic-messages": "claude-sonnet-4-6",
}


def _check_case(wire: str, case: str, fixture: Fixture) -> None:
    """Refuse a response that is not the case the capture asked for."""
    status = fixture.response.status
    if case == "model_length":
        # a 400 reaches the SDK's status-error path, as the scenario needs
        if status != 400 or not CONTEXT_LENGTH_ERRORS[wire](fixture.response):
            raise RuntimeError(
                f"a model_length capture got HTTP {status}, not a rejection of "
                "a prompt that is too long; nothing was written"
            )
        return
    if status != 200:
        raise RuntimeError(f"a {case} capture got HTTP {status}; nothing was written")
    stop_reason = WIRES[wire].stop_reason(fixture)
    if stop_reason != STOP_REASONS[(wire, case)]:
        raise RuntimeError(
            f"a {case} capture ended with {stop_reason!r}, not "
            f"{STOP_REASONS[(wire, case)]!r}; nothing was written"
        )
    if not WIRES[wire].text(fixture):
        raise RuntimeError(f"a {case} capture has no text; nothing was written")
    if WIRES[wire].usage(fixture) is None:
        raise RuntimeError(f"a {case} capture reports no usage; nothing was written")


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
    if case not in CAPTURABLE:
        raise ValueError(f"case {case!r} is not captured on request")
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
