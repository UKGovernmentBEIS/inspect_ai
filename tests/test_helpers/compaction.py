"""Native compaction requests through `MockLLM`, for tests of their events."""

from typing import Literal

import pytest

from inspect_ai._util.content import ContentData
from inspect_ai.event import Event, ModelEvent
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    ModelUsage,
    get_model,
)
from inspect_ai.model._model import CompactionNotApplied
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.tool import ToolInfo


class CompactRetryError(Exception):
    """A compaction failure `patch_compact` makes MockLLM retry."""


def compacted(n: int) -> list[ChatMessage]:
    """A provider's compacted context: its artifact plus a prompt it adds itself."""
    return [
        ChatMessageAssistant(
            content=[ContentData(data={"compaction": n})], source="generate"
        ),
        ChatMessageUser(content="Please continue working."),
    ]


def patch_compact(
    monkeypatch: pytest.MonkeyPatch,
    usages: list[ModelUsage | None],
    fail: list[Exception] | None = None,
) -> list[int]:
    """Patch `MockLLM.compact` to raise `fail` in turn, then return `usages` in turn."""
    calls: list[int] = []
    failures = list(fail or [])
    successes = list(usages)

    async def compact(
        self: MockLLM,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        calls.append(len(calls))
        if failures:
            raise failures.pop(0)
        return compacted(len(calls)), successes.pop(0)

    async def short_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(MockLLM, "compact", compact)
    monkeypatch.setattr(
        MockLLM, "should_retry", lambda self, ex: isinstance(ex, CompactRetryError)
    )
    monkeypatch.setattr("inspect_ai.model._retry._sleep", short_sleep)
    return calls


CompactionOutcome = Literal["compacted", "retried", "failed", "not-applied"]

COMPACTION_USAGE = ModelUsage(input_tokens=8, output_tokens=2, total_tokens=10)


async def native_compaction_emissions(
    monkeypatch: pytest.MonkeyPatch, outcome: CompactionOutcome
) -> list[ModelEvent]:
    """A copy of each compaction `ModelEvent` as the transcript emitted it, pending then complete.

    `outcome` is how the one `Model.compact()` call ends: `"compacted"`;
    `"retried"` (a failed attempt, then a compacted one); `"failed"`; or
    `"not-applied"` (the provider billed `COMPACTION_USAGE` but compacted
    nothing).
    """
    failures: dict[CompactionOutcome, list[Exception]] = {
        "compacted": [],
        "retried": [CompactRetryError("overloaded")],
        "failed": [RuntimeError("provider failed")],
        "not-applied": [CompactionNotApplied("nothing compacted", COMPACTION_USAGE)],
    }
    patch_compact(monkeypatch, [COMPACTION_USAGE], fail=failures[outcome])
    init_transcript(Transcript())
    emitted: list[ModelEvent] = []

    def receive(event: Event) -> None:
        if isinstance(event, ModelEvent):
            emitted.append(event.model_copy(deep=True))

    unsubscribe = transcript()._subscribe(receive)
    try:
        model = get_model("mockllm/model")
        try:
            await model.compact([ChatMessageUser(content="Hello")], [])
        except (RuntimeError, NotImplementedError):
            assert outcome in ("failed", "not-applied")
    finally:
        unsubscribe()
    return emitted
