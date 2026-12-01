"""Tests for the private `Transcript._subscribe` multi-cast API."""

import contextvars
import logging
import math
import queue
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import anyio
import anyio.from_thread
import pytest

from inspect_ai._util.constants import SKIP_TRANSCRIPT_DISPATCH
from inspect_ai._util.logger import log_to_transcript
from inspect_ai.event import Event
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._logger import LoggerEvent, LoggingMessage
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.log._transcript import (
    _QUEUED_DRAIN_SECONDS,
    Transcript,
    _transcript,
)


def _info(data: str) -> InfoEvent:
    return InfoEvent(data=data)


def _info_data(events: list[Event]) -> list[str]:
    """Project a list of (Info)Events to their string `data` for assertion."""
    out: list[str] = []
    for e in events:
        assert isinstance(e, InfoEvent)
        assert isinstance(e.data, str)
        out.append(e.data)
    return out


def test_add_subscriber_receives_events_in_order() -> None:
    """Subscriber receives events in the order they were appended."""
    tr = Transcript()
    received: list[Event] = []
    tr._subscribe(received.append)

    tr._event(_info("one"))
    tr._event(_info("two"))
    tr._event(_info("three"))

    assert _info_data(received) == ["one", "two", "three"]


def test_add_subscriber_multi_cast_to_two_subscribers() -> None:
    """Two subscribers added in turn both receive every event."""
    tr = Transcript()
    a: list[Event] = []
    b: list[Event] = []
    tr._subscribe(a.append)
    tr._subscribe(b.append)

    tr._event(_info("x"))
    tr._event(_info("y"))

    assert _info_data(a) == ["x", "y"]
    assert _info_data(b) == ["x", "y"]


def test_unsubscribe_handle_stops_delivery() -> None:
    """The returned unsubscribe callable removes the subscriber."""
    tr = Transcript()
    received: list[Event] = []
    unsubscribe = tr._subscribe(received.append)

    tr._event(_info("before"))
    unsubscribe()
    tr._event(_info("after"))

    assert _info_data(received) == ["before"]

    # Double-unsubscribe must be a no-op.
    unsubscribe()


def test_same_callback_subscribed_twice_fires_twice() -> None:
    tr = Transcript()
    received: list[Event] = []

    tr._subscribe(received.append)
    tr._subscribe(received.append)

    tr._event(_info("twice"))

    assert _info_data(received) == ["twice", "twice"]


def test_duplicate_subscription_unsubscribe_handles_are_independent() -> None:
    tr = Transcript()
    received: list[Event] = []

    first_unsubscribe = tr._subscribe(received.append)
    tr._subscribe(received.append)

    tr._event(_info("before"))
    first_unsubscribe()
    first_unsubscribe()
    tr._event(_info("after"))

    assert _info_data(received) == ["before", "before", "after"]


def test_subscriber_exception_does_not_block_other_subscribers() -> None:
    """A raising subscriber is logged but does not block siblings or the loop."""
    tr = Transcript()
    received: list[Event] = []

    def raises(_e: Event) -> None:
        raise RuntimeError("boom")

    tr._subscribe(raises)
    tr._subscribe(received.append)

    # _event itself must not raise even though `raises` does.
    with patch("inspect_ai.log._transcript.logger.warning") as warning:
        tr._event(_info("survivor"))

    assert _info_data(received) == ["survivor"]
    warning.assert_called_once_with(
        "Transcript subscriber failed",
        exc_info=True,
        extra={SKIP_TRANSCRIPT_DISPATCH: True},
    )


def test_subscriber_failure_warning_does_not_fan_out() -> None:
    """Subscriber-failure warnings must not re-enter the subscriber loop.

    Drives the *real* re-injection path used by the eval ``LogHandler``: a
    WARNING record is converted back into a transcript ``LoggerEvent``. A
    handler attached to the transcript logger mirrors that dispatch decision,
    honoring the ``SKIP_TRANSCRIPT_DISPATCH`` marker. With two always-raising
    subscribers, each must fire exactly once for the single real event —
    without the marker this fans out factorially (``T(2) = 4``).
    """
    tr = Transcript()
    calls = {"a": 0, "b": 0}

    def raises_a(_e: Event) -> None:
        calls["a"] += 1
        raise RuntimeError("boom-a")

    def raises_b(_e: Event) -> None:
        calls["b"] += 1
        raise RuntimeError("boom-b")

    class ReinjectHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            # mirror LogHandler.emit's transcript-dispatch decision
            if getattr(record, SKIP_TRANSCRIPT_DISPATCH, False):
                return
            tr._event(LoggerEvent(message=LoggingMessage._from_log_record(record)))

    handler = ReinjectHandler()
    transcript_logger = logging.getLogger("inspect_ai.log._transcript")
    transcript_logger.addHandler(handler)
    previous_level = transcript_logger.level
    transcript_logger.setLevel(logging.WARNING)
    try:
        tr._subscribe(raises_a)
        tr._subscribe(raises_b)
        tr._event(_info("outer"))
    finally:
        transcript_logger.removeHandler(handler)
        transcript_logger.setLevel(previous_level)

    assert calls == {"a": 1, "b": 1}


def test_reentrant_event_reaches_other_subscribers_once() -> None:
    tr = Transcript()
    first_seen: list[Event] = []
    second_seen: list[Event] = []

    def reentrant(event: Event) -> None:
        first_seen.append(event)
        if isinstance(event, InfoEvent) and event.data == "outer":
            tr._event(_info("inner"))

    tr._subscribe(reentrant)
    tr._subscribe(second_seen.append)

    tr._event(_info("outer"))

    assert _info_data(first_seen) == ["outer"]
    assert _info_data(second_seen) == ["inner", "outer"]


def test_reentrant_duplicate_callback_subscriptions_use_independent_guards() -> None:
    tr = Transcript()
    seen: list[str] = []

    def reentrant(event: Event) -> None:
        assert isinstance(event, InfoEvent)
        assert isinstance(event.data, str)
        seen.append(event.data)
        if event.data == "outer":
            tr._event(_info("inner"))

    tr._subscribe(reentrant)
    tr._subscribe(reentrant)

    tr._event(_info("outer"))

    assert seen == ["outer", "inner", "outer", "inner"]


@contextmanager
def _current_transcript(tr: Transcript) -> Iterator[None]:
    token = _transcript.set(tr)
    try:
        yield
    finally:
        _transcript.reset(token)


def _log_warning(message: str) -> None:
    log_to_transcript(
        logging.LogRecord(__name__, logging.WARNING, __file__, 1, message, None, None)
    )


def _label(event: Event) -> str:
    if isinstance(event, LoggerEvent):
        return event.message.message
    assert isinstance(event, InfoEvent)
    assert isinstance(event.data, str)
    return event.data


async def test_worker_thread_logs_have_one_buffer_writer_thread_and_transcript_order(
    tmp_path: Path,
) -> None:
    """With worker thread logs, one thread (the loop) writes the sample buffer, and its rows have the transcript order."""
    db = SampleBufferDatabase(str(tmp_path / "test.eval"), db_dir=tmp_path)
    tr = Transcript()
    loop_thread = threading.get_ident()
    writer_threads: set[int] = set()

    def buffer(event: Event, attachments: Mapping[str, str]) -> None:
        writer_threads.add(threading.get_ident())
        db.log_events([SampleEvent(id="sample", epoch=1, event=event)], attachments)

    def worker() -> None:
        _log_warning("warning 1")
        anyio.from_thread.run_sync(tr.info, "loop")
        _log_warning("warning 2")

    tr._subscribe_store(buffer)
    with _current_transcript(tr):
        tr.info("before")
        await anyio.to_thread.run_sync(worker)
        tr.info("after")

    with db._get_connection() as conn:
        row_ids = [row.event_id for row in db._get_events(conn, "sample", 1)]

    assert [_label(event) for event in tr.events] == [
        "before",
        "warning 1",
        "loop",
        "warning 2",
        "after",
    ]
    assert row_ids == [event.uuid for event in tr.events]
    assert writer_threads == {loop_thread}


_caller: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_caller", default=None
)


async def test_worker_thread_log_subscriber_runs_in_caller_context() -> None:
    """Subscribers see the logging caller's context vars (e.g. the active sample for hooks)."""
    tr = Transcript()
    seen: list[str | None] = []
    tr._subscribe(lambda _event: seen.append(_caller.get()))

    token = _caller.set("sample")
    try:
        with _current_transcript(tr):
            await anyio.to_thread.run_sync(_log_warning, "worker")
    finally:
        _caller.reset(token)

    assert seen == ["sample"]


def _log_warning_in_thread(message: str) -> int:
    """Log from a new thread with a copy of this context; return the thread's ident."""
    errors: list[BaseException] = []
    context = contextvars.copy_context()

    def run() -> None:
        try:
            context.run(_log_warning, message)
        except BaseException as ex:
            errors.append(ex)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []
    assert thread.ident is not None
    return thread.ident


def test_log_with_no_loop_records_on_calling_thread() -> None:
    tr = Transcript()
    threads: list[int] = []
    tr._subscribe(lambda _event: threads.append(threading.get_ident()))

    with _current_transcript(tr):
        worker = _log_warning_in_thread("worker")

    assert [_label(event) for event in tr.events] == ["worker"]
    assert threads == [worker]


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_log_after_loop_closed_is_not_recorded(backend: str) -> None:
    async def create() -> Transcript:
        return Transcript()

    tr = anyio.run(create, backend=backend)
    with _current_transcript(tr):
        _log_warning_in_thread("worker")

    assert list(tr.events) == []


async def test_worker_thread_event_does_not_make_loop_event_skip_subscriber() -> None:
    """An event a worker thread adds must not make an event the loop adds at the same time skip a subscriber (issue 6692)."""
    tr = Transcript()
    loop_thread = threading.get_ident()
    seen: list[tuple[int, str]] = []
    worker_added = threading.Event()
    release_worker = threading.Event()

    def subscriber(event: Event) -> None:
        seen.append((threading.get_ident(), _label(event)))
        if threading.get_ident() != loop_thread:
            worker_added.set()
            assert release_worker.wait(timeout=10)

    def worker() -> None:
        tr._event(InfoEvent(data="worker"))
        worker_added.set()

    tr._subscribe(subscriber)
    async with anyio.create_task_group() as tg:
        tg.start_soon(anyio.to_thread.run_sync, worker)
        assert await anyio.to_thread.run_sync(worker_added.wait, 10)
        tr.info("loop")
        release_worker.set()

    assert sorted(label for _, label in seen) == ["loop", "worker"]
    assert {thread for thread, _ in seen} == {loop_thread}


async def test_worker_thread_event_update_comes_after_the_event() -> None:
    """A worker thread's event and its update reach subscribers on the loop thread, in that order."""
    tr = Transcript()
    loop_thread = threading.get_ident()
    event = InfoEvent(data="worker", pending=True)
    # (thread, whether the transcript already holds the event): False for the add, True for the update
    seen: list[tuple[int, bool]] = []
    updated = anyio.Event()

    def subscriber(_event: Event) -> None:
        held = any(e is event for e in tr.events)
        seen.append((threading.get_ident(), held))
        if held:
            updated.set()

    def worker() -> None:
        tr._event(event)
        event.pending = None
        tr._event_updated(event)

    tr._subscribe(subscriber)
    await anyio.to_thread.run_sync(worker)
    # the worker's return does not mean the loop has run its queued records
    with anyio.fail_after(10):
        await updated.wait()

    assert seen == [(loop_thread, False), (loop_thread, True)]
    assert list(tr.events) == [event]
    assert tr.pending_events == []


async def test_flush_queued_events_records_events_of_a_joined_thread() -> None:
    """After a joined worker thread, flushing queued events records them in the order of the calls."""
    tr = Transcript()
    labels = [str(i) for i in range(100)]

    def worker() -> None:
        for label in labels:
            tr.info(label)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert list(tr.events) == []

    tr._flush_queued_events()

    assert [_label(event) for event in tr.events] == labels


async def test_active_worker_thread_cannot_hold_the_loop() -> None:
    """A worker that queues two events for each event the loop records still lets a loop task run between drains."""
    tr = Transcript()
    limit = 200
    record_seconds = 0.001
    recorded = 0
    delivered: queue.Queue[None] = queue.Queue()
    worker_stepped: queue.Queue[None] = queue.Queue()

    def subscriber(event: Event) -> None:
        nonlocal recorded
        recorded += 1
        delivered.put(None)
        # the worker queues its next events before this returns
        worker_stepped.get(timeout=10)
        time.sleep(record_seconds)

    def worker() -> None:
        queued = 1
        tr.info("0")
        for _ in range(limit):
            delivered.get(timeout=10)
            for _ in range(min(2, limit - queued)):
                tr.info(str(queued))
                queued += 1
            worker_stepped.put(None)

    per_tick: list[int] = []
    done = False

    async def ticker() -> None:
        last = 0
        while not done:
            await anyio.sleep(0)
            per_tick.append(recorded - last)
            last = recorded

    tr._subscribe(subscriber)
    async with anyio.create_task_group() as tg:
        tg.start_soon(ticker)
        await anyio.to_thread.run_sync(worker)
        done = True

    assert recorded == limit
    # each record takes at least `record_seconds`, so one drain runs at most
    # this many; trio may run the ticker before or after the loop's callbacks
    # in one scheduling batch, so two drains can fall between ticks
    assert max(per_tick) <= 2 * math.ceil(_QUEUED_DRAIN_SECONDS / record_seconds)


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_records_queued_when_the_run_ends_do_not_fail_the_run(backend: str) -> None:
    """Worker-thread records still queued when the run ends stay queued, and the run ends normally."""
    count = 50

    async def main() -> Transcript:
        tr = Transcript()
        # slow records, so the loop is still draining when `main` returns
        tr._subscribe(lambda _event: time.sleep(0.001))

        def worker() -> None:
            for i in range(count):
                tr.info(str(i))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()
        return tr

    tr = anyio.run(main, backend=backend)

    assert len(tr.events) + len(tr._queued_records) == count


async def test_worker_thread_event_error_is_logged_and_later_events_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A queued call that raises is logged, not raised, and the loop still records later queued events."""
    tr = Transcript()
    event = InfoEvent(data="worker")

    def worker() -> None:
        tr._event(event)
        tr._event(event)
        tr.info("after")

    await anyio.to_thread.run_sync(worker)
    tr._flush_queued_events()

    assert [_label(e) for e in tr.events] == ["worker", "after"]
    assert [
        (record.levelno, record.exc_info[1].__class__)
        for record in caplog.records
        if record.message == "Transcript event from another thread failed"
        and record.exc_info is not None
    ] == [(logging.WARNING, ValueError)]
