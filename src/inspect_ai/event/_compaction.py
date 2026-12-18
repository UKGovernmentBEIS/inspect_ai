from typing import Literal

from pydantic import Field

from inspect_ai.event._base import BaseEvent


class CompactionEvent(BaseEvent):
    """Compaction of conversation history."""

    event: Literal["compaction"] = Field(default="compaction")
    """Event type."""

    type: Literal["summary", "edit", "trim"] = Field(default="summary")
    """Compaction type."""

    role: str | None = Field(default=None)
    """Model role whose conversation was compacted."""

    tokens_before: int | None = Field(default=None)
    """Tokens before compaction."""

    tokens_after: int | None = Field(default=None)
    """Tokens after compaction."""

    source: str | None = Field(default=None)
    """Compaction source (e.g. 'inspect', 'claude_code', etc.)"""


def compaction_failed(event: CompactionEvent) -> bool:
    """Whether `event` records a compaction that failed (`metadata["error"]`).

    A failed compaction left the conversation as it was, so a reader that
    treats a compaction as a boundary in the conversation skips it.
    """
    return event.metadata is not None and "error" in event.metadata
