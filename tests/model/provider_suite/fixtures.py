"""Fixture schema, wire codecs and loader for the offline provider suite.

A fixture is one response a provider sends, stored as JSON under
`fixtures/<wire>/`. The schema is strict: an unknown field, wire or case, a
header outside its wire's allowlist, or a payload in a mode no scenario runs
fails test collection.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

FIXTURES_DIR = Path(__file__).parent / "fixtures"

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
    endpoints: frozenset[str]
    """Paths of the generate endpoints (POST). Any other request fails the test."""

    allowed_headers: frozenset[str]
    """Response headers a fixture may carry (lowercase)."""

    sse_event_names: bool
    """Whether this wire's SSE events carry an `event:` line."""

    stop_reasons: dict[str, str]
    """Inspect's stop reason for each wire stop reason a normal or max-token
    fixture ends with."""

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


_USAGE_READERS = {
    "openai-chat": _openai_chat_usage,
    "anthropic-messages": _anthropic_messages_usage,
}

_TEXT_READERS = {
    "openai-chat": _openai_chat_text,
    "anthropic-messages": _anthropic_messages_text,
}

_STOP_READERS = {
    "openai-chat": _openai_chat_stop_reason,
    "anthropic-messages": _anthropic_messages_stop_reason,
}

_RETRY_HEADERS = frozenset({"retry-after", "retry-after-ms", "x-should-retry"})

WIRES: dict[str, Wire] = {
    wire.name: wire
    for wire in [
        Wire(
            name="openai-chat",
            endpoints=frozenset({"/v1/chat/completions"}),
            allowed_headers=frozenset(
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
            ),
            sse_event_names=False,
            stop_reasons={"stop": "stop", "length": "max_tokens"},
        ),
        Wire(
            name="anthropic-messages",
            endpoints=frozenset({"/v1/messages"}),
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
    """One server-sent event: an optional event name and its data.

    `data` is a JSON value, or a literal string served as is.
    """

    event: str | None = None
    data: Any = Field(...)


class Response(_Strict):
    """One response. Exactly one of `body`, `text` or `events` is set."""

    status: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: dict[str, Any] | None = None
    text: str | None = None
    events: list[Event] | None = None

    @model_validator(mode="after")
    def _one_payload(self) -> Response:
        payloads = [p for p in (self.body, self.text, self.events) if p is not None]
        if len(payloads) != 1:
            raise ValueError("a response has exactly one of body, text or events")
        return self


class Fixture(_Strict):
    wire: str
    case: Case
    mode: FixtureMode
    source: Source = Field(discriminator="kind")
    response: Response

    # set by the loader: the file name without `.json`
    name: str = ""

    @model_validator(mode="after")
    def _validate(self) -> Fixture:
        wire = WIRES.get(self.wire)
        if wire is None:
            raise ValueError(f"unknown wire {self.wire!r}")
        for header, value in self.response.headers.items():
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
        """The SSE bytes of each event of a stream payload."""
        assert self.response.events is not None
        return [encode_sse_event(event) for event in self.response.events]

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
    """Load every fixture, refusing a second `ok` for a wire and mode."""
    fixtures = [load_fixture(path) for path in sorted(directory.glob("*/*.json"))]
    others = [path for path in directory.rglob("*") if path.is_file()]
    stray = [p for p in others if p.suffix != ".json" or p.parent.parent != directory]
    if stray:
        raise FixtureError(f"unexpected files in {directory}: {stray}")
    ok_seen: dict[tuple[str, str], str] = {}
    for fixture in fixtures:
        if fixture.case != "ok":
            continue
        for mode in fixture.modes:
            other = ok_seen.get((fixture.wire, mode))
            if other is not None:
                raise FixtureError(
                    f"{fixture.wire}: two ok fixtures for mode {mode!r} "
                    f"({other}, {fixture.name})"
                )
            ok_seen[(fixture.wire, mode)] = fixture.name
    return fixtures
