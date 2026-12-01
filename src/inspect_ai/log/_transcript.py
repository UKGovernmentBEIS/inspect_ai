import contextlib
import contextvars
import functools
import os
import threading
import time
import weakref
from collections import ChainMap, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from logging import getLogger
from typing import (
    TYPE_CHECKING,
    Final,
    Literal,
    NamedTuple,
    Protocol,
    TypeGuard,
    TypeVar,
    overload,
)

from pydantic import (
    JsonValue,
)
from shortuuid import uuid

from inspect_ai._util._async import LoopThread, current_loop_thread
from inspect_ai._util.constants import SKIP_TRANSCRIPT_DISPATCH
from inspect_ai._util.list import find_last_match
from inspect_ai._util.logger import warn_once
from inspect_ai.event._base import BaseEvent
from inspect_ai.event._event import Event
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._interrupt import InterruptEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._span import SpanBeginEvent
from inspect_ai.event._store import StoreEvent
from inspect_ai.event._timeline import Timeline
from inspect_ai.log._condense import (
    CallWalkCache,
    CondensedCall,
    CondensedJson,
    WalkContext,
    attachment_refs_from_object,
    condense_call_response,
    resolve_events_attachments,
)
from inspect_ai.model._chat_message import ChatMessageBase
from inspect_ai.model._model_call import ModelCall, init_call_interner
from inspect_ai.util._span import AgentSpans
from inspect_ai.util._store import (
    store,
    store_changes,
    store_events_suspended,
    store_jsonable,
)

if TYPE_CHECKING:
    from inspect_ai.log._recorders.buffer.types import TranscriptEventSink

logger = getLogger(__name__)

_QUEUED_DRAIN_SECONDS = 0.005
"""About how long one scheduled drain runs queued worker-thread records before it yields the loop."""


ET = TypeVar("ET", bound=Event)


@dataclass(frozen=True)
class _TranscriptSubscription:
    id: int
    callback: Callable[[Event, Mapping[str, str]], None]
    stores_attachments: bool
    """The subscriber keeps its own attachment store (see `Transcript._subscribe_store`)."""


class _NotifiedCall(NamedTuple):
    """The forms of a model event's call that subscribers take."""

    raw: ModelCall
    """For subscribers without an attachment store of their own."""

    stored: ModelCall
    """For subscribers that keep their own attachment store: condensed, literals stored as attachments."""

    attachments: Mapping[str, str]
    """Holds every attachment ``stored`` references, except ones released since an earlier notification gave them."""


class _EventRefs(NamedTuple):
    """Result of scanning one event for attachment references."""

    refs: set[str]
    """Attachment hashes the event references."""

    message_ids: set[str]
    """`ChatMessage.id`s encountered during the scan (memo lifetime sidecar)."""


def transcript_bounded_enabled() -> bool:
    value = os.environ.get("INSPECT_TRANSCRIPT_BOUNDED")
    if value is None:
        return False
    return value.strip().lower() not in ("0", "false", "no", "off")


DEFAULT_RESIDENT_TAIL: Final = 100
"""Default number of most-recent events a bounded transcript keeps in memory.

Shared source of truth for the resident window. Consumers that read a
recent slice of history (e.g. the ACP replay-on-attach in
``agent/_acp/session_router.py``, whose ``REPLAY_MAX_EVENTS`` is aligned to
this value) can rely on that slice being served from resident,
attachment-resolved memory rather than re-materialized from the buffer DB.
"""


_MESSAGE_REFS_BUCKET_LIMIT: Final = 4
"""Max cached content variants per message id.

Buckets exist for same-id variants (raw agent-state vs condensed
restored-event messages after a resume) — legitimately 2. Third-party
code that rewrites content via model_copy while keeping the id would
otherwise grow a bucket without bound, pinning every old payload. The
memo is an accelerator: dropping the oldest variant is always safe (it
re-scans on next sight).
"""


class _EventKeyedRefCounts:
    """Refcounts values referenced by resident events; releases on last drop.

    No lock: mutated only from the single event-loop thread, the same
    invariant the rest of ``Transcript`` relies on.
    """

    def __init__(self, on_release: Callable[[str], None]) -> None:
        self.counts: dict[str, int] = {}
        self._by_event: dict[str, set[str]] = {}
        self._on_release = on_release

    def update_event(self, event_key: str, current: set[str]) -> None:
        """Re-point one event's references at ``current``, diffing the change."""
        previous = self._by_event.get(event_key, set())
        for value in previous - current:
            self.release(value)
        for value in current - previous:
            self.counts[value] = self.counts.get(value, 0) + 1
        if current:
            self._by_event[event_key] = current
        else:
            self._by_event.pop(event_key, None)

    def release(self, value: str) -> None:
        """Drop one reference, invoking ``on_release`` when the last one goes."""
        count = self.counts.get(value, 0) - 1
        if count > 0:
            self.counts[value] = count
        else:
            self.counts.pop(value, None)
            self._on_release(value)

    def drop_events_except(self, keep: set[str]) -> None:
        """Release everything referenced only by events outside ``keep``."""
        for event_key in list(self._by_event):
            if event_key in keep:
                continue
            for value in self._by_event.pop(event_key):
                self.release(value)


class TranscriptHistoryUnavailableError(RuntimeError):
    """A transcript's event history can no longer be served.

    Raised by the bounded-memory history accessors when evicted events can't
    be materialized: either the transcript has no history provider, or the
    provider's backing store has been torn down or deleted (eg. the realtime
    sample buffer racing eval teardown). Storage-agnostic — consumers catch
    this rather than the backing store's own exception types. A
    ``RuntimeError`` subclass so callers handling "history not available"
    generically keep working.
    """


class TranscriptHistoryProvider(Protocol):
    @property
    def event_count(self) -> int: ...

    def iter_events(self) -> Iterator[Event]: ...

    def events(self) -> Sequence[Event]: ...

    def recent_events(self, n: int | None = None) -> Sequence[Event]: ...

    def events_from(self, start: int, limit: int | None = None) -> Sequence[Event]: ...

    def events_since_last(self, event_type: type[Event]) -> list[Event]: ...

    def contains_event(self, event_id: str) -> bool: ...

    def attachments(self) -> Mapping[str, str]: ...

    def attachment(self, hash: str) -> str | None: ...

    def export_transcript_events(
        self, transcript_store: "TranscriptEventSink"
    ) -> int: ...


class _TranscriptEventsView(Sequence[Event]):
    def __init__(self, transcript: "Transcript") -> None:
        self._transcript = transcript

    def __len__(self) -> int:
        return self._transcript.history.event_count

    def __iter__(self) -> Iterator[Event]:
        provider = self._transcript._history_provider
        if provider is None:
            return iter(self._transcript._events)
        return provider.iter_events()

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, BaseEvent):
            return False
        item_key = item.uuid
        if item_key is None:
            return any(event is item for event in self._transcript._events)
        if any(event.uuid == item_key for event in self._transcript._events):
            return True
        provider = self._transcript._history_provider
        if provider is None:
            return False
        if not self._transcript._events_truncated:
            return False
        return provider.contains_event(item_key)

    @overload
    def __getitem__(self, index: int) -> Event: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[Event]: ...

    def __getitem__(self, index: int | slice) -> Event | Sequence[Event]:
        if isinstance(index, slice):
            return self._slice(index)
        if index == -1:
            if self._transcript._history_provider is not None:
                recent_events = self._transcript.history.recent_events(1)
                if not recent_events:
                    raise IndexError("Transcript events index out of range")
                return recent_events[-1]
            last_event = self._transcript.history.last_event
            if last_event is None:
                raise IndexError("Transcript events index out of range")
            return last_event
        if index >= 0:
            provider = self._transcript._history_provider
            if provider is not None:
                for event_index, event in enumerate(provider.iter_events()):
                    if event_index == index:
                        return event
                raise IndexError("Transcript events index out of range")
        events = self._materialize()
        return events[index]

    def _slice(self, index: slice) -> Sequence[Event]:
        if index == slice(None, None, None):
            provider = self._transcript._history_provider
            if provider is None:
                return self._transcript._events[:]
            return provider.events()
        if index.step is None and index.stop is None and index.start is not None:
            start = index.start
            provider = self._transcript._history_provider
            if provider is not None:
                if start >= 0:
                    return provider.events_from(start)
                window = self._transcript._trailing_window(-start)
                if window is not None:
                    return window
                return provider.recent_events(-start)
        return self._materialize()[index]

    def _materialize(self) -> list[Event]:
        provider = self._transcript._history_provider
        if provider is None:
            return list(self._transcript._events)
        return list(provider.events())


class TranscriptHistory:
    """Bounded-memory access to a transcript's logical event history.

    When a transcript is running in bounded mode, older events may be evicted
    from memory and served lazily from a history provider (e.g. an on-disk
    checkpoint store). This class provides explicit, memory-aware access to the
    event history so that hot paths can avoid materializing the full history.

    Access an instance via the `Transcript.history` property. For most use cases
    the `Transcript.events` compatibility view is sufficient; prefer this class
    when you need to reason about what is resident in memory or want to read only
    a recent slice of events without materializing the entire history.
    """

    def __init__(self, transcript: "Transcript") -> None:
        self._transcript = transcript

    @property
    def event_count(self) -> int:
        """Total number of events in the logical history (resident or evicted)."""
        return self._transcript._event_count

    @property
    def resident_events(self) -> Sequence[Event]:
        """Events currently retained in memory.

        In bounded mode this may be only the most recent tail of the logical
        history rather than the full history.
        """
        return self._transcript._events

    @property
    def resident_events_truncated(self) -> bool:
        """Whether resident events are a truncated view of the full history.

        `True` when older events have been evicted from memory, meaning
        `resident_events` does not contain the complete event history.
        """
        return self._transcript._events_truncated

    @property
    def full_history_available(self) -> bool:
        """Whether the complete event history can be retrieved.

        `True` when events have not been truncated, or when a history provider
        is available to materialize evicted events.
        """
        transcript = self._transcript
        return (
            not transcript._events_truncated or transcript._history_provider is not None
        )

    @property
    def provider(self) -> TranscriptHistoryProvider | None:
        """History provider backing evicted events, if any.

        `None` when the transcript keeps all events resident in memory.
        """
        return self._transcript._history_provider

    @property
    def last_event(self) -> Event | None:
        """Most recent event, or `None` if the transcript has no events."""
        events = self._transcript._events
        return events[-1] if events else None

    def recent_events(self, n: int | None = None) -> Sequence[Event]:
        """Return the most recent events in the transcript.

        Reads from resident memory when possible, falling back to the history
        provider only when the requested events have been evicted. This avoids
        materializing the full history when only a recent slice is needed.

        Args:
            n: Number of recent events to return. If `None`, returns the full
                logical history (which may materialize evicted events from the
                provider).

        Returns:
            The most recent `n` events (or all events when `n` is `None`), in
            insertion order.

        Raises:
            TranscriptHistoryUnavailableError: If `n` is `None`, events
                have been truncated, and no history provider is available to
                materialize the full history.
        """
        transcript = self._transcript
        if n is not None and n <= 0:
            return []
        if transcript._history_provider is None:
            if n is None and transcript._events_truncated:
                raise TranscriptHistoryUnavailableError(
                    "Full transcript history is not available from this Transcript"
                )
            return transcript._events if n is None else transcript._events[-n:]
        if n is not None:
            window = transcript._trailing_window(n)
            if window is not None:
                return window
        return transcript._history_provider.recent_events(n)

    def events_from(self, start: int, limit: int | None = None) -> Sequence[Event]:
        """Return events from logical index ``start`` onward.

        Serves from resident memory when ``start`` falls inside the resident
        window, falling back to the history provider to materialize evicted
        events. Prefer this over slicing ``resident_events`` when the caller's
        position is a *logical* history index (eg. a resume cursor) that may
        point below the resident window.

        Args:
            start: Logical index (0-based) of the first event to return.
                Negative values are treated as 0.
            limit: Maximum number of events to return. ``None`` returns
                everything through the end of the history.

        Returns:
            Events from ``start`` (inclusive), in insertion order. Empty when
            ``start`` is at or past the end of the history.

        Raises:
            TranscriptHistoryUnavailableError: If events have been
                truncated, the requested range extends beyond the trailing
                resident window, and no history provider is available to
                materialize the evicted events.
        """
        transcript = self._transcript
        start = max(0, start)
        count = transcript._event_count
        if start >= count:
            return []
        if not transcript._events_truncated:
            # nothing evicted: resident events ARE the logical history. Slice
            # page-bounded in one step — copying the whole tail and then
            # trimming it would be O(remaining history) per page on large
            # transcripts.
            end = count if limit is None else start + limit
            return transcript._events[start:end]
        # Once events have been evicted, resident events are NOT a contiguous
        # suffix of the logical history (pinned/pending events survive at
        # their insertion positions), so a logical offset can't be mapped
        # into ``_events`` by suffix arithmetic — only the trailing window is
        # a memory read (see `Transcript._trailing_window` for the
        # invariant). Anything earlier must come from the provider.
        window = transcript._trailing_window(count - start, limit)
        if window is not None:
            return window
        if transcript._history_provider is None:
            raise TranscriptHistoryUnavailableError(
                "Full transcript history is not available from this Transcript"
            )
        return transcript._history_provider.events_from(start, limit)

    def events_since_last(self, event_type: type[Event]) -> list[Event]:
        """Return events from the last occurrence of a given event type onward.

        Finds the most recent event of `event_type` and returns it along with
        every event that followed it. If no event of that type exists, returns
        the full event history.

        Args:
            event_type: Event type to search for (e.g. `ModelEvent`).

        Returns:
            Events from the last matching event (inclusive) to the end of the
            transcript, or all events if no match is found.

        Raises:
            TranscriptHistoryUnavailableError: If events have been
                truncated and no history provider is available to materialize
                the full history.
        """
        transcript = self._transcript
        if transcript._events_truncated:
            if transcript._history_provider is not None:
                return transcript._history_provider.events_since_last(event_type)
            raise TranscriptHistoryUnavailableError(
                "Full transcript history is not available from this Transcript"
            )
        events = list(transcript._events)
        index = find_last_match(events, lambda event: isinstance(event, event_type))
        if index is not None:
            return events[index:]
        return events

    @overload
    def find_last(self, predicate: Callable[[Event], TypeGuard[ET]]) -> ET | None: ...

    @overload
    def find_last(self, predicate: Callable[[Event], bool]) -> Event | None: ...

    def find_last(self, predicate: Callable[[Event], bool]) -> Event | None:
        """Return the most recent event, by logical position, that matches `predicate`.

        Searches newest first and stops at the first match, so finding a
        recent event reads only recent history. The search covers the history
        as it was when `find_last` was called: events that `predicate` itself
        adds (eg. by logging) are not searched.

        With a history provider, the trailing resident window is searched
        first, then evicted events are read back from the provider in pages
        that grow from 16 to 256 events, strictly newest first, so older
        events kept in memory (pinned or pending) are found in their logical
        place. Without a provider, the resident events are searched newest
        first. No events are retained.

        Args:
            predicate: Called with each event until it returns `True`.

        Returns:
            The most recent matching event, or `None` if no event matches.

        Raises:
            TranscriptHistoryUnavailableError: If the search requires history
                that is unavailable; without a provider, this occurs after no
                resident event matches and events have been evicted.
        """
        transcript = self._transcript
        events = transcript._events  # appended to, or replaced on eviction
        resident = len(events)
        count = transcript._event_count
        truncated = transcript._events_truncated
        provider = transcript._history_provider
        trailing = max(0, min(transcript._resident_tail, resident))

        if not truncated or provider is None:
            for index in range(resident - 1, -1, -1):
                if predicate(events[index]):
                    return events[index]
            if truncated:
                raise TranscriptHistoryUnavailableError(
                    "Full transcript history is not available from this Transcript"
                )
            return None

        for index in range(resident - 1, resident - trailing - 1, -1):
            if predicate(events[index]):
                return events[index]
        end = count - trailing
        window = 16
        while end > 0:
            start = max(0, end - window)
            for event in reversed(provider.events_from(start, end - start)):
                if predicate(event):
                    return event
            end = start
            window = min(window * 2, 256)
        return None


class _CondensedModelCall(NamedTuple):
    """A model call this transcript condensed (see `CondensedCall`)."""

    call: ModelCall
    """The condensed call the event holds."""

    response: dict[str, JsonValue] | None
    """``call.response`` when it was condensed, to tell a response set in place since."""

    unescaped_request: dict[str, JsonValue]
    """``call.request`` with its literal reference text put back."""

    unescaped_response: dict[str, JsonValue] | None
    """``response`` with its literal reference text put back."""

    def subscriber_call(self) -> ModelCall:
        """The call as subscribers without an attachment store see it: the current call, with literals inline."""
        call = self.call
        response = (
            self.unescaped_response if call.response is self.response else call.response
        )
        if self.unescaped_request is call.request and response is call.response:
            return call
        return call.model_copy(
            update={"request": self.unescaped_request, "response": response}
        )


class Transcript:
    """Transcript of events."""

    _event_logger: _TranscriptSubscription | None
    _event_loggers: list[_TranscriptSubscription]
    _notifying_subscribers: set[int]
    _context: WalkContext
    _loop_thread: LoopThread | None
    _queued_records: deque[Callable[[], None]]
    _drain_scheduled: bool

    @overload
    def __init__(
        self,
        *,
        log_model_api: bool | None = None,
        bounded: bool = False,
        resident_tail: int = 100,
        history_provider: TranscriptHistoryProvider | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self,
        events: list[Event],
        log_model_api: bool | None = None,
        bounded: bool = False,
        resident_tail: int = 100,
        history_provider: TranscriptHistoryProvider | None = None,
    ) -> None: ...

    def __init__(
        self,
        events: list[Event] | None = None,
        log_model_api: bool | None = None,
        bounded: bool = False,
        resident_tail: int = 100,
        history_provider: TranscriptHistoryProvider | None = None,
    ) -> None:
        self._loop_thread = current_loop_thread()
        self._queued_records = deque()
        self._drain_scheduled = False
        self._event_logger = None
        self._event_loggers = []
        self._next_event_logger_id = 0
        self._log_model_api = log_model_api
        self._context = WalkContext(message_cache={}, only_core=False)
        self._call_walk_cache = CallWalkCache()
        # the calls this transcript condensed, by event key
        self._condensed_calls: dict[str, _CondensedModelCall] = {}
        # evicted events whose condensed calls are kept while they are alive
        self._evicted_call_events: dict[str, weakref.ref[Event]] = {}
        self._events: list[Event] = self._normalize_seeded_events(events or [])
        self._history_provider = history_provider
        self._events_view = _TranscriptEventsView(self)
        self._history = TranscriptHistory(self)
        self._attachments: dict[str, str] = {}
        self._attachment_refs_counter = _EventKeyedRefCounts(
            on_release=self._release_attachment
        )
        # Per-message attachment-ref memo (bounded mode). Buckets are lists
        # because one msg.id can hold content variants (raw agent-state vs
        # condensed restored-event message after a resume). Its lifetime rides
        # the same _EventKeyedRefCounts machinery as attachment refs, so
        # departed messages age out with their referencing events instead of
        # pinning evicted memory.
        self._message_refs_cache: dict[
            str, list[tuple[ChatMessageBase, frozenset[str]]]
        ] = {}
        self._message_refs_counter = _EventKeyedRefCounts(
            on_release=self._release_message_refs
        )
        self._timelines: list[Timeline] = []
        self._agent_spans = AgentSpans()
        for event in self._events:
            self._add_span(event)
        self._model_call_counts: dict[str, int] = {}
        self._kept_event_ids: set[str] = set()
        self._bounded = bounded
        self._resident_tail = resident_tail
        self._event_count = len(self._events)
        self._events_truncated = False
        self._pinned_event_ids: set[str] = {
            self._event_key(event)
            for event in self._events
            if isinstance(event, SampleInitEvent)
        }
        self._pending_event_ids: set[str] = {
            self._event_key(event) for event in self._events if event.pending
        }
        self._pending_events: dict[str, Event] = {
            self._event_key(event): event for event in self._events if event.pending
        }
        self._resident_event_ids: set[str] = {
            self._event_key(event) for event in self._events
        }
        self._evictable_event_ids: deque[str] = deque(
            event_key
            for event in self._events
            if self._bounded
            and (event_key := self._event_key(event))
            not in self._pinned_event_ids | self._pending_event_ids
        )
        # Re-entry guard for subscriber callbacks. If a subscriber logs while
        # handling an event, the resulting LoggerEvent should still reach all
        # other subscribers, but not recursively notify the same subscriber.
        self._notifying_subscribers = set()
        self._evict_events()

    def info(self, data: JsonValue, *, source: str | None = None) -> None:
        """Add an `InfoEvent` to the transcript.

        Args:
           data: Data associated with the event.
           source: Optional event source.
        """
        self._event(InfoEvent(source=source, data=data))

    @contextlib.contextmanager
    def step(self, name: str, type: str | None = None) -> Iterator[None]:
        """Context manager for recording StepEvent.

        The `step()` context manager is deprecated and will be removed in a future version.
        Please use the `span()` context manager instead.

        Args:
            name (str): Step name.
            type (str | None): Optional step type.
        """
        warn_once(
            logger,
            "The `transcript().step()` context manager is deprecated and will "
            + "be removed in a future version. Please replace the call to step() "
            + "with a call to span().",
        )
        yield

    @property
    def events(self) -> Sequence[Event]:
        """Compatibility view of the logical event history.

        For unbounded or provider-free transcripts this returns resident events.
        For bounded transcripts with a history provider this returns a lazy view
        over the full logical history. Iteration, random indexing, and some slices
        may read and materialize events from the provider; hot paths should use
        `history.resident_events`, `history.event_count`, `history.last_event`, or
        `history.recent_events()`.
        """
        if self._history_provider is None or not self._events_truncated:
            return self._events
        return self._events_view

    @property
    def history(self) -> TranscriptHistory:
        """Explicit bounded-memory event history access."""
        return self._history

    @property
    def pending_events(self) -> Sequence[Event]:
        """Currently-pending events in insertion order."""
        return list(self._pending_events.values())

    @property
    def attachments(self) -> dict[str, str]:
        return self._attachments

    @property
    def timelines(self) -> Sequence[Timeline]:
        return self._timelines

    def add_timeline(self, timeline: Timeline) -> None:
        """Add a named timeline to the transcript.

        Args:
            timeline: Timeline to add.

        Raises:
            ValueError: If a timeline with the same name already exists.
        """
        for existing in self._timelines:
            if existing.name == timeline.name:
                raise ValueError(
                    f"A timeline with the name '{timeline.name}' already exists."
                )
        self._timelines.append(timeline)

    def _event(self, event: Event) -> None:
        self._on_loop_thread(self._add_event, event)

    def _add_event(self, event: Event) -> None:
        track_pending = event.uuid is not None
        event_key = self._ensure_event_key(event)
        # Duplicate detection covers RESIDENT events only — tracking every
        # historical uuid would defeat bounded memory, so re-appending a uuid
        # whose original was evicted is accepted (incrementing _event_count)
        # even though the buffer database collapses both rows to one logical
        # event. That puts logical offsets out of sync with buffer rows, which the
        # control channel's cursor paging assumes aligned; no production path
        # re-appends an evicted uuid (event *updates* go through
        # _event_updated, which doesn't increment the count), so this is a
        # documented limitation rather than a guarded one.
        if event_key in self._resident_event_ids:
            raise ValueError(f"Duplicate event uuid: {event_key}")
        self._process_event(event)
        self._events.append(event)
        self._add_span(event)
        self._resident_event_ids.add(event_key)
        self._set_attachment_refs(event)
        self._event_count += 1
        self._update_pin_state(event)
        if track_pending:
            self._update_pending(event)
        self._update_evictable_state(event)
        self._evict_events()

    def _extend_restored_events(
        self,
        events: Sequence[Event],
        attachments: Mapping[str, str],
        *,
        notify_subscribers: bool = False,
    ) -> None:
        """Append condensed events restored from a checkpoint.

        The events are stored and delivered to subscribers with their
        ``attachment://`` references resolved from ``attachments``, except
        ``ModelEvent.call``, which stays condensed (resolving every restored
        call payload is costly and only the raw API-call view reads it).
        ``attachments`` is retained and each event's references are counted
        from its condensed form, so the checkpointer can seed its transcript
        store from the condensed events and bounded eviction releases them as
        before. The caller's events are not mutated.
        """
        condensed_events = self._normalize_seeded_events(events)
        event_keys: list[str] = []
        new_event_keys: set[str] = set()
        for event in condensed_events:
            event_key = self._ensure_event_key(event)
            if event_key in self._resident_event_ids or event_key in new_event_keys:
                raise ValueError(f"Duplicate event uuid: {event_key}")
            event_keys.append(event_key)
            new_event_keys.add(event_key)

        resolved_events = resolve_events_attachments(
            condensed_events, attachments, "core"
        )
        self._attachments.update(attachments)
        for condensed, event, event_key in zip(
            condensed_events, resolved_events, event_keys
        ):
            self._events.append(event)
            self._add_span(event)
            self._resident_event_ids.add(event_key)
            if isinstance(event, ModelEvent) and event.call is not None:
                self._condensed_calls[event_key] = _CondensedModelCall(
                    call=event.call,
                    response=event.call.response,
                    unescaped_request=event.call.request,
                    unescaped_response=event.call.response,
                )
            self._set_attachment_refs(condensed)
            self._event_count += 1
            self._update_pin_state(event)
            self._update_pending(event)
            if self._bounded and self._is_evictable_event_key(event_key):
                self._evictable_event_ids.append(event_key)
            if notify_subscribers:
                self._notify_subscribers(event)
        self._evict_events()

    def _add_span(self, event: Event) -> None:
        if isinstance(event, SpanBeginEvent):
            self._agent_spans.add(event)

    def _agent_span(self, span_id: str) -> str | None:
        """The innermost agent span at or above the span `span_id`, from the spans begun in this transcript (see `AgentSpans`).

        Raises:
            ValueError: No span `span_id` was begun in this transcript, or the span tree has a `parent_id` cycle.
        """
        if span_id not in self._agent_spans:
            raise ValueError(
                f"The span {span_id!r} was not begun in this transcript: its SpanBeginEvent must be recorded before the span is named."
            )
        return self._agent_spans.agent_span(span_id)

    def _event_updated(self, event: Event) -> None:
        self._on_loop_thread(self._update_event, event)

    def _update_event(self, event: Event) -> None:
        if self._is_resident(event):
            self._process_event(event)
            self._set_attachment_refs(event)
            self._update_pin_state(event)
            self._update_pending(event)
            self._update_evictable_state(event)
            self._evict_events()
        else:
            self._process_event(event, retain_attachments=False)
            self._update_pending(event)
            self._prune_unreferenced_attachments()

    def _on_loop_thread(self, record: Callable[[Event], None], event: Event) -> None:
        """Record an event on the event loop thread of this transcript.

        The transcript and its subscribers are not thread-safe. On another
        thread (for example in `to_thread`, which copies the context and so
        the transcript), this function adds `record` to this transcript's
        queue, schedules `_drain_queued_events` on the loop thread if no
        drain is pending, and returns. The queued record runs in a copy of
        the caller's context, because trio does not copy it. If the record
        raises, the error is logged, not raised. The loop runs the queued
        records in the order of the calls. A call on the loop thread runs at
        once, so an update made there can reach subscribers before the queued
        add of the same event from a worker thread.

        Until the record runs, the transcript does not contain the event,
        even for the worker thread that recorded it. The record reads the
        event when it runs, so after recording an event a worker thread may
        change it only to complete it and then call `_event_updated`. It must
        not change fields the loop writes (`ModelEvent.call`), because the
        loop may overwrite the change. If a worker completes an event before
        the loop runs the add, subscribers see only the completed state, and
        hooks may get it twice.

        The caller creates the event, so the event keeps its time and span.
        If the loop has finished (an asyncio loop is closed, or a trio run has
        ended) and no drain is pending, the record is dropped, the transcript
        does not get the event, and no error goes to the caller. With
        `asyncio.run` or `anyio.run`, the eval log is written before the loop
        finishes. A record queued while a drain is pending stays in the queue
        if the loop finishes before that drain runs it, and so does a record
        a drain could not reschedule for (see `_drain_queued_events`). A
        transcript that was created where no loop runs records on the calling
        thread.
        """
        loop_thread = self._loop_thread
        if loop_thread is None or loop_thread.ident == threading.get_ident():
            record(event)
        else:

            def record_or_log() -> None:
                try:
                    record(event)
                except Exception:
                    logger.warning(
                        "Transcript event from another thread failed",
                        exc_info=True,
                        extra={SKIP_TRANSCRIPT_DISPATCH: True},
                    )

            queued = functools.partial(contextvars.copy_context().run, record_or_log)
            self._queued_records.append(queued)
            if not self._drain_scheduled:
                self._drain_scheduled = True
                try:
                    loop_thread.call_soon(self._drain_queued_events)
                except RuntimeError:
                    self._drain_scheduled = False
                    with contextlib.suppress(ValueError):
                        self._queued_records.remove(queued)

    def _drain_queued_events(self) -> None:
        """Record queued events for about `_QUEUED_DRAIN_SECONDS`, then schedule another drain if more remain.

        The loop has one drain pending at a time (two threads that record at
        the same moment may each schedule one), so a loop turn spends about
        `_QUEUED_DRAIN_SECONDS` on queued records, plus the time of the last
        record a drain starts, and other tasks get a turn between drains. The
        drain clears `_drain_scheduled` before it runs records, so a record
        queued during the drain that the drain does not run schedules the
        next one. A worker that records faster than the subscribers run
        builds a backlog that the loop works off about `_QUEUED_DRAIN_SECONDS`
        per turn; nothing slows the worker down, and the saved-result flush
        (`_flush_queued_events`) runs what remains. If the loop has finished,
        the drain does not reschedule and the remaining records stay in the
        queue.
        """
        self._drain_scheduled = False
        deadline = time.monotonic() + _QUEUED_DRAIN_SECONDS
        while self._queued_records and time.monotonic() < deadline:
            self._queued_records.popleft()()
        if self._queued_records and not self._drain_scheduled:
            assert self._loop_thread is not None
            self._drain_scheduled = True
            try:
                self._loop_thread.call_soon(self._drain_queued_events)
            except RuntimeError:
                self._drain_scheduled = False

    def _flush_queued_events(self) -> None:
        """Record the events that other threads queued before this call, without yielding to the loop.

        A worker thread that has returned may still have events in the queue
        (see `_on_loop_thread`). The places that write a transcript into a
        saved result call this first: the sample in the eval log, the events
        of a retried attempt, the re-scored sample, and the checkpoint
        snapshot. Because it does not
        yield, no other task can change state between a caller's state
        capture and its transcript export. Other readers see a worker-thread
        event once a scheduled drain has recorded it. An event that a
        subscriber's own joined worker thread records during this call
        misses that saved result, and a later drain records it. Must be
        called on the loop thread.
        """
        assert self._loop_thread is None or (
            self._loop_thread.ident == threading.get_ident()
        )
        for _ in range(len(self._queued_records)):
            # a record may run a nested call that takes records counted here
            if not self._queued_records:
                return
            self._queued_records.popleft()()

    def _update_pending(self, event: Event) -> None:
        """Reflect ``event``'s current pending state in the sidecar."""
        if event.uuid is None:
            return
        event_key = self._event_key(event)
        if event.pending:
            self._pending_events[event_key] = event
        else:
            self._pending_events.pop(event_key, None)

    def _process_event(self, event: Event, *, retain_attachments: bool = True) -> None:
        if isinstance(event, ModelEvent) and event.call is not None:
            is_error = bool(event.call.error)
            if not is_error:
                if self._log_model_api is True:
                    pass
                elif self._log_model_api is False:
                    event.call = None
                else:
                    event_key = self._event_key(event)
                    if event_key not in self._kept_event_ids:
                        from inspect_ai._util.constants import (
                            DEFAULT_LOG_MODEL_API_CALLS,
                        )

                        count = self._model_call_counts.get(event.model, 0)
                        if count < DEFAULT_LOG_MODEL_API_CALLS:
                            self._model_call_counts[event.model] = count + 1
                            self._kept_event_ids.add(event_key)
                        else:
                            event.call = None

        if not isinstance(event, ModelEvent) or event.call is None:
            self._notify_subscribers(event)
            return

        condensed = self._condensed_call(event)
        if condensed is not None:
            self._renotify_condensed_call(
                event, condensed, retain_attachments=retain_attachments
            )
            return

        # Raw transcript consumers observe the original inline payload;
        # subscribers that keep their own attachment store take the call
        # condensed, as the event holds it.
        raw_call = event.call
        if retain_attachments:
            condensed_call = self._condense_model_call(raw_call)
            self._condensed_calls[self._event_key(event)] = _CondensedModelCall(
                call=condensed_call.call,
                response=condensed_call.call.response,
                unescaped_request=condensed_call.unescaped.request,
                unescaped_response=condensed_call.unescaped.response,
            )
            self._notify_subscribers(
                event,
                _NotifiedCall(raw_call, condensed_call.call, self._attachments),
            )
            event.call = condensed_call.call
        else:
            # the event is not resident, so its call stays raw and the
            # attachments condensing makes are not retained
            call_attachments: dict[str, str] = {}
            condensed_call = self._call_walk_cache.condense(
                raw_call, call_attachments, self._context
            )
            self._notify_subscribers(
                event,
                _NotifiedCall(
                    raw_call,
                    condensed_call.call,
                    ChainMap(call_attachments, self._attachments),
                ),
            )

    def _renotify_condensed_call(
        self,
        event: ModelEvent,
        condensed: "_CondensedModelCall",
        *,
        retain_attachments: bool,
    ) -> None:
        """Notify subscribers of an event whose call this transcript condensed.

        Subscribers without an attachment store of their own get the call
        with its literals inline (see `CondensedCall.unescaped`). A response
        set on the call in place (see `_condense_replaced_response`) is raw:
        they take it as it is, and it is condensed for the others.
        """
        call = condensed.call
        raw_call = condensed.subscriber_call()
        stored_call = call
        attachments: Mapping[str, str] = self._attachments
        replaced = call.response is not condensed.response
        response: CondensedJson | None = None
        response_attachments: dict[str, str] = {}
        if replaced and call.response is not None:
            response = condense_call_response(call.response, response_attachments)
            stored_call = call.model_copy(update={"response": response.condensed})
            attachments = ChainMap(response_attachments, self._attachments)
        self._notify_subscribers(
            event, _NotifiedCall(raw_call, stored_call, attachments)
        )
        if retain_attachments and replaced:
            self._attachments.update(response_attachments)
            self._condense_replaced_response(event, condensed, response)

    def _condense_model_call(self, call: ModelCall) -> CondensedCall:
        return self._call_walk_cache.condense(call, self.attachments, self._context)

    def _condensed_call(self, event: Event) -> "_CondensedModelCall | None":
        """The condensation of the event's call, if this transcript produced the call.

        A call is condensed once: condensing it again would store its
        references as literal text.
        """
        if (
            not isinstance(event, ModelEvent)
            or event.call is None
            or event.uuid is None
        ):
            return None
        condensed = self._condensed_calls.get(event.uuid)
        return (
            condensed
            if condensed is not None and condensed.call is event.call
            else None
        )

    def _condense_replaced_response(
        self,
        event: ModelEvent,
        condensed: "_CondensedModelCall",
        response: CondensedJson | None,
    ) -> None:
        """Hold the condensed form of a raw response set on a condensed call in place.

        Completing a call with an error sets its error response in place
        (see `Model._record_model_interaction`). Subscribers are notified
        before this, so those without an attachment store of their own take
        the response raw.

        Args:
            event: The event.
            condensed: The event's condensed call.
            response: The response condensed into this transcript's
                attachments (None when the response was cleared).
        """
        call = condensed.call
        call.response = response.condensed if response is not None else None
        self._condensed_calls[self._event_key(event)] = condensed._replace(
            response=call.response,
            unescaped_response=response.unescaped if response is not None else None,
        )

    def _notify_subscribers(
        self, event: Event, call: "_NotifiedCall | None" = None
    ) -> None:
        """Notify subscribers of an event.

        Args:
            event: The event.
            call: For a model event, the forms of its call each kind of
                subscriber takes. Without it, every subscriber takes the
                event's call as it is.
        """
        attachments = call.attachments if call is not None else self._attachments
        held_call = event.call if isinstance(event, ModelEvent) else None
        try:
            for event_logger in list(self._event_loggers):
                if call is not None and isinstance(event, ModelEvent):
                    event.call = (
                        call.stored if event_logger.stores_attachments else call.raw
                    )
                self._notify_subscriber(event_logger, event, attachments)
        finally:
            if call is not None and isinstance(event, ModelEvent):
                event.call = held_call

    def _notify_subscriber(
        self,
        event_logger: _TranscriptSubscription,
        event: Event,
        attachments: Mapping[str, str],
    ) -> None:
        subscriber_id = event_logger.id
        if subscriber_id in self._notifying_subscribers:
            return
        self._notifying_subscribers.add(subscriber_id)
        try:
            try:
                event_logger.callback(event, attachments)
            except Exception:
                # Tag this record so the eval LogHandler does NOT re-inject
                # it as a LoggerEvent — that would re-enter this loop and
                # fan out combinatorially across other failing subscribers.
                logger.warning(
                    "Transcript subscriber failed",
                    exc_info=True,
                    extra={SKIP_TRANSCRIPT_DISPATCH: True},
                )
        finally:
            self._notifying_subscribers.remove(subscriber_id)

    def _set_attachment_refs(self, event: Event) -> None:
        if not self._bounded:
            return

        event_key = self._event_key(event)
        event_refs = self._attachment_refs(event)
        self._attachment_refs_counter.update_event(event_key, event_refs.refs)
        self._message_refs_counter.update_event(event_key, event_refs.message_ids)

    def _attachment_refs(self, event: Event) -> _EventRefs:
        message_ids: set[str] = set()

        def message_refs(msg: ChatMessageBase) -> frozenset[str] | None:
            # Identity-first, like WalkContext.message_cache and
            # MessagePoolIndex: in-place mutation without an id refresh hits
            # the pre-mutation entry. Safe by direction, not id discipline
            # (react/multiple_choice mutate and keep the id): refs are minted
            # only inside walk_chat_message, which copies, so a live message
            # never gains one — a stale hit over-retains, never loses content.
            msg_id = msg.id
            if msg_id is None:
                return None
            message_ids.add(msg_id)
            bucket = self._message_refs_cache.get(msg_id)
            if bucket is not None:
                for cached_msg, cached_refs in bucket:
                    if cached_msg is msg:
                        return cached_refs
                # identity miss: an ==-equal clone reuses the entry WITHOUT
                # being inserted (per-event model_copy clones would otherwise
                # grow the bucket unboundedly). == is cheap here: clones share
                # field objects, so comparisons short-circuit on identity. A
                # metadata value whose __eq__ returns a non-bool (numpy array,
                # pandas Series, torch tensor) makes the enclosing pydantic
                # comparison raise instead of returning False — ValueError for
                # numpy/pandas, RuntimeError for torch, anything for a custom
                # type, hence the broad catch. This runs on the unswallowed
                # Transcript._event path, so a raise would error the task; a
                # miss just costs the rescan below.
                try:
                    for cached_msg, cached_refs in bucket:
                        if cached_msg == msg:
                            return cached_refs
                except Exception:
                    pass
            refs = frozenset(attachment_refs_from_object(msg))
            if bucket is not None:
                if len(bucket) >= _MESSAGE_REFS_BUCKET_LIMIT:
                    del bucket[0]
                bucket.append((msg, refs))
            else:
                self._message_refs_cache[msg_id] = [(msg, refs)]
            return refs

        refs = attachment_refs_from_object(event, message_refs=message_refs)
        return _EventRefs(refs=refs, message_ids=message_ids)

    def _release_attachment(self, ref: str) -> None:
        self._attachments.pop(ref, None)

    def _release_message_refs(self, msg_id: str) -> None:
        self._message_refs_cache.pop(msg_id, None)

    def _prune_unreferenced_attachments(self) -> None:
        if not self._bounded:
            return

        counts = self._attachment_refs_counter.counts
        for ref in list(self._attachments):
            if ref not in counts:
                self._attachments.pop(ref, None)

    def _trailing_window(self, n: int, limit: int | None = None) -> list[Event] | None:
        """The newest ``n`` logical events, served from resident memory.

        The eviction invariant this relies on — maintained by
        :meth:`_evict_events`, and the single place it should be reasoned
        about: eviction removes only the *oldest evictable* events, while
        pinned and pending events survive at their insertion positions. Older
        positions in ``_events`` may therefore be gapped relative to the
        logical history, but the trailing ``min(_resident_tail,
        len(_events))`` elements are always exactly the newest logical
        events, in order.

        Returns the window (optionally capped at ``limit`` events from its
        start) when ``n`` lies within that guarantee, else ``None`` — the
        caller must then materialize from the history provider (or fail).
        """
        if n > min(self._resident_tail, len(self._events)):
            return None
        first = len(self._events) - n
        end = len(self._events) if limit is None else first + limit
        return self._events[first:end]

    def _evict_events(self) -> None:
        if not self._bounded:
            return

        resident_tail = max(self._resident_tail, 0)
        evicted_event_ids: set[str] = set()
        while len(self._evictable_event_ids) > resident_tail:
            event_key = self._evictable_event_ids.popleft()
            if not self._is_evictable_event_key(event_key):
                continue
            evicted_event_ids.add(event_key)

        if evicted_event_ids:
            self._keep_evicted_calls(evicted_event_ids)
            self._events = [
                event
                for event in self._events
                if self._event_key(event) not in evicted_event_ids
            ]
            self._resident_event_ids.difference_update(evicted_event_ids)
            self._events_truncated = True
            self._prune_pin_state()

    def _keep_evicted_calls(self, evicted_event_ids: set[str]) -> None:
        """Keep the condensed calls of evicted events while the events are alive.

        Whoever holds an evicted event can still re-notify it (`Model.generate`
        does after completing it, with its timings). Subscribers without an
        attachment store then need the call with its literals put back, which
        the condensed call alone cannot give once the event's attachments are
        released. Pruning drops a call once its event is freed.
        """
        for event in self._events:
            event_key = self._event_key(event)
            if event_key in evicted_event_ids and event_key in self._condensed_calls:
                self._evicted_call_events[event_key] = weakref.ref(event)

    def _prune_pin_state(self) -> None:
        resident_event_keys = self._resident_event_ids
        self._pinned_event_ids.intersection_update(resident_event_keys)
        self._pending_event_ids.intersection_update(resident_event_keys)
        self._evictable_event_ids = deque(
            event_key
            for event_key in self._evictable_event_ids
            if self._is_evictable_event_key(event_key)
        )
        if self._bounded:
            self._kept_event_ids.intersection_update(resident_event_keys)
            self._evicted_call_events = {
                event_key: ref
                for event_key, ref in self._evicted_call_events.items()
                if ref() is not None
            }
            self._condensed_calls = {
                event_key: condensed
                for event_key, condensed in self._condensed_calls.items()
                if event_key in resident_event_keys
                or event_key in self._evicted_call_events
            }
            self._prune_model_call_counts()
            self._prune_attachment_refs(resident_event_keys)

    def _prune_model_call_counts(self) -> None:
        self._model_call_counts = {}
        for event in self._events:
            if not isinstance(event, ModelEvent):
                continue
            event_key = self._event_key(event)
            if event_key not in self._kept_event_ids:
                continue
            self._model_call_counts[event.model] = (
                self._model_call_counts.get(event.model, 0) + 1
            )

    def _prune_attachment_refs(self, resident_event_keys: set[str]) -> None:
        self._attachment_refs_counter.drop_events_except(resident_event_keys)
        self._message_refs_counter.drop_events_except(resident_event_keys)

    def _is_resident(self, event: Event) -> bool:
        return event.uuid is not None and event.uuid in self._resident_event_ids

    def _update_pin_state(self, event: Event) -> None:
        event_key = self._event_key(event)
        if isinstance(event, SampleInitEvent):
            self._pinned_event_ids.add(event_key)
        if event.pending:
            self._pending_event_ids.add(event_key)
        else:
            self._pending_event_ids.discard(event_key)

    def _update_evictable_state(self, event: Event) -> None:
        if not self._bounded:
            return
        event_key = self._event_key(event)
        if not self._is_evictable_event_key(event_key):
            return
        if event_key in self._evictable_event_ids:
            return

        evictable_index = 0
        for resident_event in self._events:
            if resident_event is event:
                self._evictable_event_ids.insert(evictable_index, event_key)
                return
            resident_event_key = self._event_key(resident_event)
            if self._is_evictable_event_key(resident_event_key):
                evictable_index += 1
        self._evictable_event_ids.append(event_key)

    def _is_evictable_event_key(self, event_key: str) -> bool:
        return (
            event_key in self._resident_event_ids
            and event_key not in self._pinned_event_ids
            and event_key not in self._pending_event_ids
        )

    def _event_key(self, event: Event) -> str:
        if event.uuid is None:
            raise ValueError("Transcript event is missing uuid")
        return event.uuid

    def _ensure_event_key(self, event: Event) -> str:
        if event.uuid is None:
            event.uuid = uuid()
        return event.uuid

    @staticmethod
    def _normalize_seeded_events(events: Sequence[Event]) -> list[Event]:
        """Assign UUIDs to seeded events without mutating caller-owned objects."""
        copied_events: list[Event] = []
        for event in events:
            if event.uuid is None:
                event = event.model_copy()
                event.uuid = uuid()
            copied_events.append(event)
        return copied_events

    def _subscribe(self, event_logger: Callable[[Event], None]) -> Callable[[], None]:
        return self._add_subscription(
            self._create_subscription(
                lambda event, _attachments: event_logger(event),
                stores_attachments=False,
            )
        )

    def _subscribe_store(
        self, event_logger: Callable[[Event, Mapping[str, str]], None]
    ) -> Callable[[], None]:
        """Subscribe a consumer that keeps its own attachment store.

        Such a subscriber (the sample buffer, the checkpoint transcript
        store) is given each model event's call condensed, as this
        transcript holds it, with literal reference text stored as
        attachments. Every other field is raw. With each event it is given
        the attachments the call references, except ones released since an
        earlier notification of the same call gave them.
        """
        return self._add_subscription(
            self._create_subscription(event_logger, stores_attachments=True)
        )

    def _add_subscription(
        self, subscription: _TranscriptSubscription
    ) -> Callable[[], None]:
        self._event_loggers.append(subscription)
        unsubscribed = False

        def unsubscribe() -> None:
            nonlocal unsubscribed
            if not unsubscribed:
                unsubscribed = True
                self._event_loggers.remove(subscription)

        return unsubscribe

    def _create_subscription(
        self,
        callback: Callable[[Event, Mapping[str, str]], None],
        *,
        stores_attachments: bool,
    ) -> _TranscriptSubscription:
        self._next_event_logger_id += 1
        return _TranscriptSubscription(
            id=self._next_event_logger_id,
            callback=callback,
            stores_attachments=stores_attachments,
        )


def transcript() -> Transcript:
    """Get the current `Transcript`."""
    active_transcript = _transcript.get()
    if active_transcript is None:
        active_transcript = Transcript()
        _transcript.set(active_transcript)
    return active_transcript


def record_interrupt_event(
    *,
    source: Literal["user_cancel", "limit", "system"],
    interrupted: Literal["generate", "tool_call", "between_turns"],
    interrupted_tool_call_id: str | None = None,
    interrupted_model_event_id: str | None = None,
) -> None:
    """Append an `InterruptEvent` to the current transcript.

    Internal helper used by Inspect's cancellation machinery — the ACP
    `cancel_current_turn` path, sample-level limit handlers, and system
    shutdown. Not a public API for agent authors.

    Args:
        source: What caused the interrupt — an ACP client cancel,
            a sample limit, or system shutdown.
        interrupted: What was running at the moment of the interrupt.
        interrupted_tool_call_id: ``ToolEvent.id`` of the in-flight
            tool call, if any.
        interrupted_model_event_id: ``ModelEvent.uuid`` of the
            in-flight model call, if any.
    """
    transcript()._event(
        InterruptEvent(
            source=source,
            interrupted=interrupted,
            interrupted_tool_call_id=interrupted_tool_call_id,
            interrupted_model_event_id=interrupted_model_event_id,
        )
    )


@contextlib.contextmanager
def track_store_changes() -> Iterator[None]:
    """Log a `StoreEvent` with the store changes made in the block.

    The changes are logged on every exit, including when the block raises or
    is cancelled. On that path any failure to log them, including a
    `BaseException`, is logged as a warning rather than raised (and a failure
    of the warning is ignored), so it cannot replace the block's exception.
    `KeyboardInterrupt` and `SystemExit` are the exception: they propagate.
    Nothing is logged on `GeneratorExit` (an abandoned span being finalized).
    """
    if store_events_suspended():
        yield
        return

    before = store_jsonable(store())

    def log_changes() -> None:
        after = store_jsonable(store())
        changes = store_changes(before, after)
        if changes:
            transcript()._event(StoreEvent(changes=changes))

    try:
        yield
    except GeneratorExit:
        # an abandoned span may be finalized in another context, where
        # store() and transcript() are not the span's
        raise
    except BaseException:
        try:
            log_changes()
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException:
            try:
                logger.warning("Unable to log store changes for span", exc_info=True)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException:
                pass
        raise
    log_changes()


def init_transcript(transcript: Transcript) -> None:
    _transcript.set(transcript)
    init_call_interner(transcript._log_model_api is True)


_transcript: ContextVar[Transcript | None] = ContextVar(
    "subtask_transcript", default=None
)
