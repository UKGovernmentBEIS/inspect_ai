from typing import Literal

from pydantic import Field, JsonValue

from inspect_ai.event._base import BaseEvent


class InfoEvent(BaseEvent):
    """Event with custom info/data."""

    event: Literal["info"] = Field(default="info")
    """Event type."""

    source: str | None = Field(default=None)
    """Optional source for info event."""

    data: JsonValue = None
    """Data provided with event.

    Defaults to None so events round-trip through log serialization,
    which writes with exclude_none=True (a None data is omitted from
    the written JSON and must not fail validation on read).
    """
