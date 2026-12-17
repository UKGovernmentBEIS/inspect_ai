import abc
import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from logging import getLogger
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, TypeAlias

from pydantic import BaseModel, ConfigDict, JsonValue

from inspect_ai._display.core.display import TaskDisplayMetric

from ..._log import EvalSampleSummary

if TYPE_CHECKING:
    from .history import SampleHistory

logger = getLogger(__name__)

JsonData: TypeAlias = dict[str, JsonValue]


def parse_sample_metadata(
    contents: str | bytes,
    *,
    id: str | int,
    epoch: int,
    field: str = "metadata",
) -> dict[str, Any] | None:
    """Parse persisted sample metadata (or another sample `field`), warning when it is not a JSON object."""
    try:
        value = json.loads(contents)
        if not isinstance(value, dict):
            raise ValueError(f"sample {field} must be a JSON object")
        return value
    except ValueError as ex:
        logger.warning(
            "Unable to read sample %s for id=%s epoch=%s: %s",
            field,
            id,
            epoch,
            ex,
        )
        return None


class TranscriptEventSink(Protocol):
    def merge_message_pool_entry(self, msg_id: str, message: str) -> int: ...

    def merge_call_pool_entry(self, call_hash: str, call: str) -> int: ...

    def attachment_refs_from_json(self, value: str) -> set[str]: ...

    def merge_attachment_refs(
        self,
        refs: set[str],
        attachment_lookup: Callable[[str], str | None],
    ) -> None: ...

    def merge_condensed_event(
        self,
        logical_id: str,
        event: Mapping[str, JsonValue],
        attachment_lookup: Callable[[str], str | None],
    ) -> None: ...


class Samples(BaseModel):
    model_config = ConfigDict(ser_json_inf_nan="constants")

    samples: list[EvalSampleSummary]
    metrics: list[TaskDisplayMetric]
    refresh: int
    etag: str


class EventData(BaseModel):
    id: int
    event_id: str
    sample_id: str
    epoch: int
    event: JsonData


class AttachmentData(BaseModel):
    id: int
    sample_id: str
    epoch: int
    hash: str
    content: str


class MessagePoolData(BaseModel):
    id: int
    sample_id: str
    epoch: int
    msg_id: str
    data: str


class CallPoolData(BaseModel):
    id: int
    sample_id: str
    epoch: int
    hash: str
    data: str


class BufferRowMarks(NamedTuple):
    """Highest row id already read, per table, for one sample."""

    events: int = 0
    attachments: int = 0
    message_pool: int = 0
    call_pool: int = 0


class BufferEventRow(BaseModel):
    event_id: str
    data: str


class BufferAttachmentRow(BaseModel):
    hash: str
    content: str


class BufferPoolRow(BaseModel):
    key: str
    """``msg_id`` for the message pool, ``hash`` for the call pool."""

    data: str


class BufferRows(BaseModel):
    """One sample's buffer rows, in insertion order, in the buffer's own format."""

    events: list[BufferEventRow] = []
    attachments: list[BufferAttachmentRow] = []
    message_pool: list[BufferPoolRow] = []
    call_pool: list[BufferPoolRow] = []

    def empty(self) -> bool:
        return not (
            self.events or self.attachments or self.message_pool or self.call_pool
        )


class SampleRowsAfter(NamedTuple):
    rows: BufferRows
    marks: BufferRowMarks


class SampleData(BaseModel):
    model_config = ConfigDict(ser_json_inf_nan="constants")

    events: list[EventData]
    attachments: list[AttachmentData]
    message_pool: list[MessagePoolData] = []
    call_pool: list[CallPoolData] = []


class SegmentRef(BaseModel):
    id: int
    """Segment id (matches `Segment.id` in the manifest)."""
    member_name: str
    """File inside the segment zip to extract (e.g. "42_0.json")."""
    direct_url: str | None
    """Presigned URL for the segment zip, or None when unavailable."""


class PendingSampleUrls(BaseModel):
    segments: list[SegmentRef]
    """Segments to fetch, already pruned by the server against the cursors."""
    complete: bool
    """Whether the sample has completed (matches EvalSampleSummary.completed)."""
    has_more: bool = False
    """True when the server truncated the segment list (more remain past this chunk)."""


class SampleBuffer(abc.ABC):
    @classmethod
    @abc.abstractmethod
    def running_tasks(cls, log_dir: str) -> list[str] | None: ...

    @abc.abstractmethod
    def get_samples(
        self, etag: str | None = None
    ) -> Samples | Literal["NotModified"] | None:
        """Get the manifest of all running samples.

        Args:
          etag: Optional etag (returned in `Samples`) for checking
            whether there are any changes in the datatabase.

        Returns:
          - `Samples` if the database exists and has updates
          - "NotModifed" if the database exists and has no updates.
          - None if the database no longer exists

        """
        ...

    @abc.abstractmethod
    def get_sample_data(
        self,
        id: str | int,
        epoch: int,
        after_event_id: int | None = None,
        after_attachment_id: int | None = None,
        after_message_pool_id: int | None = None,
        after_call_pool_id: int | None = None,
    ) -> SampleData | None:
        """Get event and attachment data for a sample.

        Args:
          id: Sample id
          epoch: Sample epoch
          after_event_id: Optional. Fetch only event data greater than this id.
          after_attachment_id: Optional. Fetch only attachment data greater than this id.
          after_message_pool_id: Optional. Fetch only message pool data greater than this id.
          after_call_pool_id: Optional. Fetch only call pool data greater than this id.

        Returns:
          - `SampleData` with event, attachment, and pool data.
          - None if the database no longer exists
        """
        ...

    async def get_sample_data_async(
        self,
        id: str | int,
        epoch: int,
        after_event_id: int | None = None,
        after_attachment_id: int | None = None,
        after_message_pool_id: int | None = None,
        after_call_pool_id: int | None = None,
    ) -> SampleData | None:
        """Get sample data after the given cursors, using async I/O when available."""
        return self.get_sample_data(
            id=id,
            epoch=epoch,
            after_event_id=after_event_id,
            after_attachment_id=after_attachment_id,
            after_message_pool_id=after_message_pool_id,
            after_call_pool_id=after_call_pool_id,
        )

    @abc.abstractmethod
    def get_sample_metadata(self, id: str | int, epoch: int) -> dict[str, Any] | None:
        """Get the full metadata persisted for a sample, if available."""
        ...

    @abc.abstractmethod
    def get_sample_store(self, id: str | int, epoch: int) -> dict[str, Any] | None:
        """Get the final store persisted for a completed sample, if available."""
        ...

    @abc.abstractmethod
    def sample_event_count(self, id: str | int, epoch: int) -> int:
        """Return the number of distinct events recorded for a sample."""
        ...

    @abc.abstractmethod
    def sample_has_event(self, id: str | int, epoch: int, event_id: str) -> bool:
        """Return whether the sample contains an event with ``event_id``."""
        ...

    @abc.abstractmethod
    def export_transcript_events(
        self, id: str | int, epoch: int, transcript_store: TranscriptEventSink
    ) -> int:
        """Export a sample's full event history into a transcript event sink."""
        ...

    @abc.abstractmethod
    def open_sample_history_tail(
        self,
        id: str | int,
        epoch: int,
        n: int,
    ) -> AbstractContextManager["SampleHistory"]:
        """Open a consistent snapshot of the last ``n`` sample events.

        The yielded history is page-scoped: its pools carry only the entries
        referenced by the page's events (position-keyed, possibly sparse) and
        ``SampleHistory.events_data`` raises ``RuntimeError``. Use
        ``open_sample_history`` when dense full pools are required.
        """
        ...

    @abc.abstractmethod
    def open_sample_history_from(
        self,
        id: str | int,
        epoch: int,
        start: int,
        limit: int | None = None,
    ) -> AbstractContextManager["SampleHistory"]:
        """Open a consistent sample-history snapshot from ``start`` onward.

        ``limit`` caps the number of events read (``None`` = through the end),
        so cursored page readers don't materialize the full remaining history
        to serve one page.

        The yielded history is page-scoped: its pools carry only the entries
        referenced by the page's events (position-keyed, possibly sparse) and
        ``SampleHistory.events_data`` raises ``RuntimeError``. Use
        ``open_sample_history`` when dense full pools are required.
        """
        ...

    @abc.abstractmethod
    def open_sample_history(
        self,
        id: str | int,
        epoch: int,
    ) -> AbstractContextManager["SampleHistory"]:
        """Open a consistent snapshot of the full sample history."""
        ...

    @abc.abstractmethod
    def cleanup(self) -> None:
        """Remove this buffer's backing storage."""
        ...
