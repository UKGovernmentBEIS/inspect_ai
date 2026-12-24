"""Fixture schema, wire codecs and loader for the offline provider suite.

A fixture is one response a provider sends, stored as JSON under
`fixtures/<wire>/`. The schema is strict: an unknown field, wire or case, a
header outside its wire's allowlist, or a payload in a mode no scenario runs
fails test collection.
"""

from __future__ import annotations

import binascii
import importlib
import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

import grpc
from google.protobuf.json_format import ParseDict, ParseError
from google.protobuf.message import Message
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# xai_sdk ships no type stubs; going through import_module keeps mypy out of it
CHAT_PB2: Any = importlib.import_module("xai_sdk.proto").chat_pb2

Case = Literal[
    "ok",
    "rate_limit",
    "transient",
    "mid_stream_error",
    "bad_request",
    "content_filter",
    "model_length",
    "max_tokens",
]
FixtureMode = Literal["streamed", "non_streamed", "both"]
Mode = Literal["streamed", "non_streamed"]

# Streaming modes of the scenario rows that serve each case (other than `ok`,
# which every row may serve). A fixture whose mode covers none of these is
# refused: no scenario would run it.
CASE_MODES: dict[str, tuple[Mode, ...]] = {
    "ok": ("streamed", "non_streamed"),
    "rate_limit": ("streamed", "non_streamed"),
    "transient": ("streamed", "non_streamed"),
    "mid_stream_error": ("streamed",),
    "bad_request": ("non_streamed",),
    "content_filter": ("streamed", "non_streamed"),
    "model_length": ("non_streamed",),
    "max_tokens": ("streamed", "non_streamed"),
}


class Usage(NamedTuple):
    input_tokens: int
    output_tokens: int
    total_tokens: int | None = None
    """Set when the wire reports a total."""


@dataclass(frozen=True)
class Wire:
    """A wire format: its generate endpoints, header allowlist and payload readers."""

    name: str
    endpoints: tuple[str, ...]
    """Patterns (regular expressions, matched whole) of the generate endpoints'
    paths (POST). Any other request fails the test."""

    allowed_headers: frozenset[str]
    """Response headers a fixture may carry (lowercase)."""

    sse_event_names: bool
    """Whether this wire's SSE events carry an `event:` line."""

    stop_reasons: dict[str, str]
    """Inspect's stop reason for each wire stop reason a normal or max-token
    fixture ends with."""

    aws_event_stream: bool = False
    """Whether a stream is AWS event-stream frames rather than server-sent events.

    Each event then names its message type (`event` or `exception`) and its
    event or exception type, and its data is the frame's JSON payload.
    """

    grpc: bool = False
    """Whether the wire is gRPC: its endpoints are method names, and a
    response's payload is `grpc` (a status and protobuf messages)."""

    def is_endpoint(self, path: str) -> bool:
        """Whether `path` is one of the wire's generate endpoints."""
        return any(re.fullmatch(pattern, path) for pattern in self.endpoints)

    @property
    def stream_content_type(self) -> str:
        """The content type a stream is served with, unless a fixture sets one."""
        return (
            "application/vnd.amazon.eventstream"
            if self.aws_event_stream
            else "text/event-stream"
        )

    def usage(self, fixture: Fixture) -> Usage | None:
        """Token usage a fixture reports, or None when it reports none."""
        return _USAGE_READERS[self.name](fixture.response)

    def text(self, fixture: Fixture) -> str:
        """The text of the response's first choice or message."""
        return _TEXT_READERS[self.name](fixture.response)

    def stop_reason(self, fixture: Fixture) -> str | None:
        """The wire's own stop reason (`finish_reason`, `stop_reason`)."""
        return _STOP_READERS[self.name](fixture.response)


def _dicts(response: Response) -> list[dict[str, Any]]:
    return [e.data for e in response.events or [] if isinstance(e.data, dict)]


def _openai_chat_text(response: Response) -> str:
    if response.body is not None:
        return response.body["choices"][0]["message"].get("content") or ""
    return "".join(
        choice["delta"].get("content") or ""
        for data in _dicts(response)
        for choice in data.get("choices", [])
        if choice.get("index", 0) == 0
    )


def _openai_chat_stop_reason(response: Response) -> str | None:
    if response.body is not None:
        return response.body["choices"][0].get("finish_reason")
    reasons = [
        choice["finish_reason"]
        for data in _dicts(response)
        for choice in data.get("choices", [])
        if choice.get("finish_reason")
    ]
    return reasons[-1] if reasons else None


def _anthropic_messages_text(response: Response) -> str:
    """The text blocks' text, joined by newlines as `ChatMessage.text` joins them."""
    if response.body is not None:
        blocks = response.body.get("content", [])
        return "\n".join(b["text"] for b in blocks if b.get("type") == "text")
    texts: dict[int, str] = {}
    for data in _dicts(response):
        if data.get("type") == "content_block_start":
            block = data["content_block"]
            if block.get("type") == "text":
                texts[data["index"]] = block.get("text", "")
        elif (
            data.get("type") == "content_block_delta"
            and data["delta"].get("type") == "text_delta"
        ):
            texts[data["index"]] += data["delta"]["text"]
    return "\n".join(texts[index] for index in sorted(texts))


def _anthropic_messages_stop_reason(response: Response) -> str | None:
    if response.body is not None:
        return response.body.get("stop_reason")
    reasons = [
        data["delta"]["stop_reason"]
        for data in _dicts(response)
        if data.get("type") == "message_delta" and data["delta"].get("stop_reason")
    ]
    return reasons[-1] if reasons else None


def _openai_chat_usage(response: Response) -> Usage | None:
    usage: Any = None
    if response.body is not None:
        usage = response.body.get("usage")
    elif response.events is not None:
        for event in response.events:
            if isinstance(event.data, dict) and event.data.get("usage"):
                usage = event.data["usage"]
    if not isinstance(usage, dict):
        return None
    # Inspect's input tokens exclude cache reads and writes
    details = usage.get("prompt_tokens_details") or {}
    cached = (details.get("cached_tokens") or 0) + (
        details.get("cache_write_tokens") or 0
    )
    return Usage(
        usage["prompt_tokens"] - cached,
        usage["completion_tokens"],
        usage.get("total_tokens"),
    )


def _anthropic_messages_usage(response: Response) -> Usage | None:
    if response.body is not None:
        usage = response.body.get("usage")
        if not isinstance(usage, dict):
            return None
        return Usage(usage["input_tokens"], usage["output_tokens"])
    input_tokens: int | None = None
    output_tokens: int | None = None
    for event in response.events or []:
        if not isinstance(event.data, dict):
            continue
        if event.data.get("type") == "message_start":
            usage = event.data["message"]["usage"]
            input_tokens = usage["input_tokens"]
            output_tokens = usage.get("output_tokens")
        elif event.data.get("type") == "message_delta":
            usage = event.data["usage"]
            output_tokens = usage["output_tokens"]
            # The final counts are totals; a null input count keeps the first
            if usage.get("input_tokens") is not None:
                input_tokens = usage["input_tokens"]
    if input_tokens is None or output_tokens is None:
        return None
    return Usage(input_tokens, output_tokens)


def _openai_responses_final(response: Response) -> dict[str, Any] | None:
    """The response object: the body, or the one a stream's terminal event carries."""
    if response.body is not None:
        return response.body
    final = None
    for data in _dicts(response):
        if data.get("type") in ("response.completed", "response.incomplete"):
            final = data["response"]
    return final


def _openai_responses_text(response: Response) -> str:
    """The message items' output text parts, joined as `ChatMessage.text` joins them."""
    final = _openai_responses_final(response) or {}
    return "\n".join(
        part["text"]
        for item in final.get("output", [])
        if item.get("type") == "message"
        for part in item.get("content", [])
        if part.get("type") == "output_text"
    )


def _openai_responses_stop_reason(response: Response) -> str | None:
    """`completed`, or the reason an incomplete response gives."""
    final = _openai_responses_final(response)
    if final is None:
        return None
    if final.get("status") == "incomplete":
        return (final.get("incomplete_details") or {}).get("reason")
    return final.get("status")


def _openai_responses_usage(response: Response) -> Usage | None:
    usage = (_openai_responses_final(response) or {}).get("usage")
    if not isinstance(usage, dict):
        return None
    # Inspect's input tokens exclude cache reads and writes
    details = usage.get("input_tokens_details") or {}
    cached = (details.get("cached_tokens") or 0) + (
        details.get("cache_write_tokens") or 0
    )
    return Usage(
        usage["input_tokens"] - cached,
        usage["output_tokens"],
        usage.get("total_tokens"),
    )


def _google_chunks(response: Response) -> list[dict[str, Any]]:
    """The response bodies: the body, or each streamed chunk."""
    return [response.body] if response.body is not None else _dicts(response)


def _google_texts(chunk: dict[str, Any]) -> list[str]:
    candidates = chunk.get("candidates") or [{}]
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return [p["text"] for p in parts if "text" in p and not p.get("thought")]


def _google_genai_text(response: Response) -> str:
    """The first candidate's non-thought text.

    A body's text parts are joined as `ChatMessage.text` joins them; a
    stream's fragments are concatenated, as Inspect merges them into one part.
    Inspect ends that part at a signature, thought or other part, so text
    after one would start a second part: no capture has that, and it is
    refused rather than predicted.
    """
    if response.body is not None:
        return "\n".join(_google_texts(response.body))
    fragments: list[str] = []
    ended = False
    for chunk in _dicts(response):
        candidates = chunk.get("candidates") or [{}]
        for part in (candidates[0].get("content") or {}).get("parts") or []:
            if part.get("text") and not part.get("thought"):
                if ended:
                    raise ValueError(
                        "a Gemini stream with text after a signature, thought or "
                        "other part is not supported: Inspect keeps it as a "
                        "separate text part"
                    )
                fragments.append(part["text"])
                ended = bool(part.get("thoughtSignature"))
            elif fragments:
                ended = True
    return "".join(fragments)


def _google_genai_stop_reason(response: Response) -> str | None:
    reasons = [
        candidate["finishReason"]
        for chunk in _google_chunks(response)
        for candidate in (chunk.get("candidates") or [])[:1]
        if candidate.get("finishReason")
    ]
    return reasons[-1] if reasons else None


def _google_genai_usage(response: Response) -> Usage | None:
    usage = None
    for chunk in _google_chunks(response):
        if isinstance(chunk.get("usageMetadata"), dict):
            usage = chunk["usageMetadata"]
    if usage is None:
        return None
    # Inspect's input tokens exclude the cached prompt and include tool-use
    # prompts; its output tokens include thoughts
    prompt = usage.get("promptTokenCount") or 0
    cached = usage.get("cachedContentTokenCount") or 0
    return Usage(
        max(prompt - cached, 0) + (usage.get("toolUsePromptTokenCount") or 0),
        (usage.get("candidatesTokenCount") or 0)
        + (usage.get("thoughtsTokenCount") or 0),
        usage.get("totalTokenCount") or 0,
    )


def _bedrock_events(response: Response, event_type: str) -> list[dict[str, Any]]:
    return [
        e.data
        for e in response.events or []
        if e.message_type == "event" and e.event == event_type
    ]


def _bedrock_converse_text(response: Response) -> str:
    """The text blocks' text, joined by newlines as `ChatMessage.text` joins them."""
    if response.body is not None:
        blocks = response.body.get("output", {}).get("message", {}).get("content", [])
        return "\n".join(b["text"] for b in blocks if "text" in b)
    texts: dict[int, str] = {}
    for data in _bedrock_events(response, "contentBlockDelta"):
        # Inspect drops empty deltas, so a block of only empty text is no block
        if data["delta"].get("text"):
            texts[data["contentBlockIndex"]] = (
                texts.get(data["contentBlockIndex"], "") + data["delta"]["text"]
            )
    return "\n".join(texts[index] for index in sorted(texts))


def _bedrock_converse_stop_reason(response: Response) -> str | None:
    if response.body is not None:
        return response.body.get("stopReason")
    reasons = [d["stopReason"] for d in _bedrock_events(response, "messageStop")]
    return reasons[-1] if reasons else None


def _bedrock_converse_usage(response: Response) -> Usage | None:
    if response.body is not None:
        usage = response.body.get("usage")
    else:
        reports = [
            m["usage"]
            for m in _bedrock_events(response, "metadata")
            if m.get("usage") is not None
        ]
        if len(reports) > 1:
            raise ValueError(
                "a Bedrock stream with more than one usage report is not "
                "supported: Inspect keeps the latest nonzero one"
            )
        usage = reports[0] if reports else None
    if not isinstance(usage, dict):
        return None
    # Converse reports cache reads and writes apart from inputTokens
    return Usage(
        usage["inputTokens"],
        usage["outputTokens"],
        usage.get("totalTokens"),
    )


def _grok_messages(response: Response) -> list[Any]:
    """The protobuf messages of a `grpc` payload (none for other payloads)."""
    if response.grpc is None:
        return []
    return response.grpc.parsed_messages()


def _grok_outputs(response: Response) -> list[Any]:
    """The first output of each message: the response's, or each chunk's."""
    return [
        output
        for message in _grok_messages(response)
        for output in message.outputs
        if output.index == 0
    ]


def _xai_grpc_text(response: Response) -> str:
    """The first output's content: the response's, or the chunks' deltas joined."""
    outputs = _grok_outputs(response)
    if response.grpc is not None and response.grpc.chunks is not None:
        return "".join(output.delta.content for output in outputs)
    return "".join(output.message.content for output in outputs)


def _xai_grpc_stop_reason(response: Response) -> str | None:
    reasons = [
        output.DESCRIPTOR.fields_by_name["finish_reason"]
        .enum_type.values_by_number[output.finish_reason]
        .name
        for output in _grok_outputs(response)
        if output.finish_reason
    ]
    return reasons[-1] if reasons else None


def _xai_grpc_usage(response: Response) -> Usage | None:
    """The last usage a message reports (a proto3 zero usage reports none)."""
    usage = None
    for message in _grok_messages(response):
        if message.usage.ByteSize():
            usage = message.usage
    if usage is None:
        return None
    # Inspect's input tokens exclude cached tokens, and its output tokens
    # include reasoning that xAI reports outside the completion tokens
    output_tokens = usage.completion_tokens
    reasoning = usage.reasoning_tokens
    if reasoning and usage.total_tokens >= (
        usage.prompt_tokens + output_tokens + reasoning
    ):
        output_tokens += reasoning
    return Usage(
        usage.prompt_tokens - usage.cached_prompt_text_tokens,
        output_tokens,
        usage.total_tokens,
    )


_USAGE_READERS = {
    "openai-chat": _openai_chat_usage,
    "openai-responses": _openai_responses_usage,
    "anthropic-messages": _anthropic_messages_usage,
    "google-genai": _google_genai_usage,
    "bedrock-converse": _bedrock_converse_usage,
    "xai-grpc": _xai_grpc_usage,
}

_TEXT_READERS = {
    "openai-chat": _openai_chat_text,
    "openai-responses": _openai_responses_text,
    "anthropic-messages": _anthropic_messages_text,
    "google-genai": _google_genai_text,
    "bedrock-converse": _bedrock_converse_text,
    "xai-grpc": _xai_grpc_text,
}

_STOP_READERS = {
    "openai-chat": _openai_chat_stop_reason,
    "openai-responses": _openai_responses_stop_reason,
    "anthropic-messages": _anthropic_messages_stop_reason,
    "google-genai": _google_genai_stop_reason,
    "bedrock-converse": _bedrock_converse_stop_reason,
    "xai-grpc": _xai_grpc_stop_reason,
}

_RETRY_HEADERS = frozenset({"retry-after", "retry-after-ms", "x-should-retry"})

_OPENAI_HEADERS = frozenset(
    {
        "content-type",
        "x-request-id",
        "x-ratelimit-limit-requests",
        "x-ratelimit-limit-tokens",
        "x-ratelimit-remaining-requests",
        "x-ratelimit-remaining-tokens",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
    }
    | _RETRY_HEADERS
)

WIRES: dict[str, Wire] = {
    wire.name: wire
    for wire in [
        Wire(
            name="openai-chat",
            endpoints=("/v1/chat/completions",),
            allowed_headers=_OPENAI_HEADERS,
            sse_event_names=False,
            stop_reasons={"stop": "stop", "length": "max_tokens"},
        ),
        Wire(
            name="openai-responses",
            endpoints=("/v1/responses",),
            allowed_headers=_OPENAI_HEADERS,
            sse_event_names=True,
            stop_reasons={"completed": "stop", "max_output_tokens": "max_tokens"},
        ),
        Wire(
            name="anthropic-messages",
            endpoints=("/v1/messages",),
            allowed_headers=frozenset(
                {
                    "content-type",
                    "request-id",
                    "anthropic-ratelimit-requests-limit",
                    "anthropic-ratelimit-requests-remaining",
                    "anthropic-ratelimit-requests-reset",
                    "anthropic-ratelimit-tokens-limit",
                    "anthropic-ratelimit-tokens-remaining",
                    "anthropic-ratelimit-tokens-reset",
                    "anthropic-ratelimit-input-tokens-limit",
                    "anthropic-ratelimit-input-tokens-remaining",
                    "anthropic-ratelimit-input-tokens-reset",
                    "anthropic-ratelimit-output-tokens-limit",
                    "anthropic-ratelimit-output-tokens-remaining",
                    "anthropic-ratelimit-output-tokens-reset",
                }
                | _RETRY_HEADERS
            ),
            sse_event_names=True,
            stop_reasons={"end_turn": "stop", "max_tokens": "max_tokens"},
        ),
        Wire(
            name="google-genai",
            endpoints=(
                r"/v1beta/models/[^/:]+:(generateContent|streamGenerateContent)",
            ),
            # Inspect's HttpHooks reads x-request-id into ModelEvent.request_ids
            allowed_headers=frozenset({"content-type", "x-request-id"}),
            sse_event_names=False,
            stop_reasons={"STOP": "stop", "MAX_TOKENS": "max_tokens"},
        ),
        Wire(
            name="bedrock-converse",
            endpoints=(r"/model/[^/]+/(converse|converse-stream)",),
            # botocore reads the error code from x-amzn-errortype
            allowed_headers=frozenset(
                {"content-type", "x-amzn-requestid", "x-amzn-errortype"}
            ),
            sse_event_names=False,
            stop_reasons={"end_turn": "stop", "max_tokens": "max_tokens"},
            aws_event_stream=True,
        ),
        Wire(
            name="xai-grpc",
            endpoints=(r"/xai_api\.Chat/(GetCompletion|GetCompletionChunk)",),
            # initial and trailing metadata the API sends (no SDK or Inspect
            # code reads them; they identify the request)
            allowed_headers=frozenset(
                {
                    "x-request-id",
                    "x-ratelimit-limit-requests",
                    "x-ratelimit-limit-tokens",
                    "x-ratelimit-remaining-requests",
                    "x-ratelimit-remaining-tokens",
                }
            ),
            sse_event_names=False,
            stop_reasons={"REASON_STOP": "stop", "REASON_MAX_LEN": "max_tokens"},
            grpc=True,
        ),
    ]
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RecordedSource(_Strict):
    """Captured from the live API by a capture script."""

    kind: Literal["recorded"]
    date: str
    model: str
    sdk_version: str


class IncidentSource(_Strict):
    """Reconstructed from a real failure."""

    kind: Literal["incident"]
    date: str
    model: str | None = None
    evidence: str


class DocumentedSource(_Strict):
    """Written from the provider's published reference."""

    kind: Literal["documented"]
    date: str
    url: str
    evidence: str


Source = RecordedSource | IncidentSource | DocumentedSource


class Event(_Strict):
    """One stream event: an optional event name and its data.

    On an SSE wire, `data` is a JSON value, or a literal string served as is.
    On an AWS event-stream wire, `message_type` is set, `event` is the event
    or exception type, and `data` is the frame's JSON object.
    """

    event: str | None = None
    message_type: Literal["event", "exception"] | None = None
    data: Any = Field(...)


class Grpc(_Strict):
    """A gRPC call's outcome: its status, details, trailing metadata and messages.

    Messages are protobuf JSON. `message` is the one `GetChatCompletionResponse`
    of a non-streamed call that succeeds; `chunks` are the
    `GetChatCompletionChunk`s of a streamed call, which the status (an error
    or `OK`) follows. An error before any message sets neither.
    """

    status: str = "OK"
    """The gRPC status code's name, such as `UNAVAILABLE`."""

    details: str = ""
    trailers: dict[str, str] = Field(default_factory=dict)
    message: dict[str, Any] | None = None
    chunks: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def _validate(self) -> Grpc:
        if self.status not in grpc.StatusCode.__members__:
            raise ValueError(f"unknown gRPC status {self.status!r}")
        if self.message is not None and self.chunks is not None:
            raise ValueError("a gRPC response has a message or chunks, not both")
        if self.message is not None and self.status != "OK":
            raise ValueError("a non-streamed gRPC error carries no message")
        if self.status == "OK" and not (self.message is not None or self.chunks):
            raise ValueError("a gRPC response with status OK has messages")
        # refuse a message the protobuf types cannot hold, at collection
        try:
            self.parsed_messages()
        except ParseError as ex:
            raise ValueError(f"a gRPC message does not parse: {ex}") from ex
        return self

    @property
    def code(self) -> grpc.StatusCode:
        return grpc.StatusCode[self.status]

    def parsed_messages(self) -> list[Message]:
        """The message, or each chunk, as a protobuf object."""
        if self.message is not None:
            return [ParseDict(self.message, CHAT_PB2.GetChatCompletionResponse())]
        return [
            ParseDict(chunk, CHAT_PB2.GetChatCompletionChunk())
            for chunk in self.chunks or []
        ]

    def encode_messages(self) -> list[bytes]:
        """Each message's serialized bytes, as the server sends them."""
        return [m.SerializeToString() for m in self.parsed_messages()]


class Response(_Strict):
    """One response. Exactly one of `body`, `text`, `events` or `grpc` is set.

    On a gRPC wire `status` is the HTTP status (200), `headers` the initial
    metadata, and `grpc` the call's outcome.
    """

    status: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: dict[str, Any] | None = None
    text: str | None = None
    events: list[Event] | None = None
    grpc: Grpc | None = None

    @model_validator(mode="after")
    def _one_payload(self) -> Response:
        payloads = [
            p for p in (self.body, self.text, self.events, self.grpc) if p is not None
        ]
        if len(payloads) != 1:
            raise ValueError("a response has exactly one of body, text, events or grpc")
        return self


class Fixture(_Strict):
    wire: str
    case: Case
    mode: FixtureMode
    source: Source = Field(discriminator="kind")
    response: Response
    extra_ok: bool = False
    """A second normal response for its wire and modes, with a shape the
    wire's main `ok` lacks. Only the rows that run extra `ok` fixtures
    serve it; the other rows keep the main `ok`."""

    # set by the loader: the file name without `.json`
    name: str = ""

    @model_validator(mode="after")
    def _validate(self) -> Fixture:
        wire = WIRES.get(self.wire)
        if wire is None:
            raise ValueError(f"unknown wire {self.wire!r}")
        if self.extra_ok and self.case != "ok":
            raise ValueError("only an ok fixture can be an extra ok")
        grpc_payload = self.response.grpc
        if (grpc_payload is not None) != wire.grpc:
            raise ValueError(
                f"{self.wire} is a gRPC wire: its response's payload is grpc"
                if wire.grpc
                else f"{self.wire} is not a gRPC wire: its response has no grpc"
            )
        metadata = list(self.response.headers.items())
        if grpc_payload is not None:
            if self.response.status != 200:
                raise ValueError("a gRPC response has HTTP status 200")
            if grpc_payload.chunks is not None and self.mode != "streamed":
                raise ValueError("a stream payload (chunks) must have mode 'streamed'")
            if grpc_payload.message is not None and self.mode != "non_streamed":
                raise ValueError("a gRPC message must have mode 'non_streamed'")
            if (
                grpc_payload.message is None
                and not grpc_payload.chunks
                and self.response.headers
            ):
                raise ValueError(
                    "a gRPC error with no messages is trailers-only: "
                    "its metadata goes in trailers, not headers"
                )
            metadata += grpc_payload.trailers.items()
        for header, value in metadata:
            if not value.isascii():
                raise ValueError(f"header {header!r} has a non-ASCII value")
            if header != header.lower():
                raise ValueError(f"header {header!r} must be lowercase")
            if header not in wire.allowed_headers:
                raise ValueError(
                    f"header {header!r} is not on the {self.wire} allowlist"
                )
        if self.response.events is not None:
            if self.mode != "streamed":
                raise ValueError("a stream payload (events) must have mode 'streamed'")
            for event in self.response.events:
                if wire.aws_event_stream:
                    if event.message_type is None or event.event is None:
                        raise ValueError(
                            f"{self.wire} events name their message type and "
                            "event or exception type"
                        )
                    if not isinstance(event.data, dict):
                        raise ValueError(f"{self.wire} event data is a JSON object")
                    continue
                if event.message_type is not None:
                    raise ValueError(f"{self.wire} events carry no message type")
                if event.event is not None and not wire.sse_event_names:
                    raise ValueError(f"{self.wire} events carry no event name")
        if not set(self.modes) & set(CASE_MODES[self.case]):
            raise ValueError(
                f"no scenario runs a {self.case!r} fixture in mode {self.mode!r}"
            )
        return self

    @property
    def modes(self) -> tuple[Mode, ...]:
        """The streaming modes whose cells this fixture fills."""
        return ("streamed", "non_streamed") if self.mode == "both" else (self.mode,)

    def encode_events(self) -> list[bytes]:
        """The bytes of each event of a stream payload: SSE or event-stream frames."""
        assert self.response.events is not None
        encode = (
            encode_event_stream_frame
            if WIRES[self.wire].aws_event_stream
            else encode_sse_event
        )
        return [encode(event) for event in self.response.events]

    def encode_body(self) -> bytes:
        """The bytes of a body or text payload."""
        if self.response.body is not None:
            return json.dumps(self.response.body).encode()
        assert self.response.text is not None
        return self.response.text.encode()


def encode_sse_event(event: Event) -> bytes:
    data = event.data if isinstance(event.data, str) else json.dumps(event.data)
    lines = [] if event.event is None else [f"event: {event.event}"]
    lines.extend(f"data: {line}" for line in data.split("\n"))
    return ("\n".join(lines) + "\n\n").encode()


def encode_event_stream_frame(event: Event) -> bytes:
    """One AWS event-stream message: prelude, headers, JSON payload and CRCs.

    An `event` message carries `:event-type`, an `exception` message
    `:exception-type`; both carry `:message-type` and `:content-type`.
    """
    assert event.message_type is not None and event.event is not None
    type_header = ":event-type" if event.message_type == "event" else ":exception-type"
    headers = b"".join(
        _event_stream_header(name, value)
        for name, value in [
            (":message-type", event.message_type),
            (type_header, event.event),
            (":content-type", "application/json"),
        ]
    )
    payload = json.dumps(event.data).encode()
    total = 12 + len(headers) + len(payload) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude += struct.pack(">I", binascii.crc32(prelude))
    message = prelude + headers + payload
    return message + struct.pack(">I", binascii.crc32(message))


def _event_stream_header(name: str, value: str) -> bytes:
    """A string-valued (type 7) event-stream header."""
    name_bytes = name.encode()
    value_bytes = value.encode()
    return (
        struct.pack(">B", len(name_bytes))
        + name_bytes
        + struct.pack(">BH", 7, len(value_bytes))
        + value_bytes
    )


class FixtureError(Exception):
    pass


def load_fixture(path: Path) -> Fixture:
    """Load and validate one fixture file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        fixture = Fixture.model_validate({**data, "name": path.stem})
    except (ValueError, ValidationError) as ex:
        raise FixtureError(f"{path}: {ex}") from ex
    if "name" in data:
        raise FixtureError(f"{path}: 'name' is not a fixture field")
    if path.parent.name != fixture.wire:
        raise FixtureError(
            f"{path}: a {fixture.wire} fixture belongs in fixtures/{fixture.wire}/"
        )
    return fixture


def load_fixtures(directory: Path = FIXTURES_DIR) -> list[Fixture]:
    """Load every fixture.

    A wire has one main `ok` per mode. An extra `ok` needs the main `ok` of
    each of its modes, which the rows that do not run extras serve.
    """
    fixtures = [load_fixture(path) for path in sorted(directory.glob("*/*.json"))]
    others = [path for path in directory.rglob("*") if path.is_file()]
    stray = [p for p in others if p.suffix != ".json" or p.parent.parent != directory]
    if stray:
        raise FixtureError(f"unexpected files in {directory}: {stray}")
    ok_seen: dict[tuple[str, str], str] = {}
    for fixture in fixtures:
        if fixture.case != "ok" or fixture.extra_ok:
            continue
        for mode in fixture.modes:
            other = ok_seen.get((fixture.wire, mode))
            if other is not None:
                raise FixtureError(
                    f"{fixture.wire}: two ok fixtures for mode {mode!r} "
                    f"({other}, {fixture.name})"
                )
            ok_seen[(fixture.wire, mode)] = fixture.name
    for fixture in fixtures:
        if not fixture.extra_ok:
            continue
        for mode in fixture.modes:
            if (fixture.wire, mode) not in ok_seen:
                raise FixtureError(
                    f"{fixture.name}: an extra ok needs the {fixture.wire} "
                    f"main ok for mode {mode!r}"
                )
    return fixtures
