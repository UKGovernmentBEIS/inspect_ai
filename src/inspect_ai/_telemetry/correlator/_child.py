"""The live correlator's process: reads Inspect's messages and Tetragon's events.

Two reader threads put events and messages on one queue, and the main thread
(the worker) does all the attribution and export. The stdin reader answers
heartbeats at once, with the worker's progress.
"""

import json
import queue
import subprocess
import threading
import time
from logging import getLogger
from typing import IO, Any, Callable, Literal, NamedTuple, Sequence

from pydantic import BaseModel

from .._registrations import ExecFinished, ExecRegistration, ExecStarted
from ._live import (
    EventOutput,
    LiveCorrelator,
    ProcessSpan,
    RecordSink,
    RootMissingOutput,
)
from ._protocol import (
    ContainerKnown,
    Heartbeat,
    HeartbeatRequest,
    ParentMessage,
    Ready,
    SampleEnded,
    SampleFinalized,
    SampleStarted,
    Shutdown,
    Stats,
    decode_parent_message,
    encode,
)
from ._tetragon import parse_events

logger = getLogger(__name__)

PROCESS_SPAN_TYPE = "inspect_process_span"


class JsonlSink:
    """Writes the correlator's output as JSON lines, as the offline command does."""

    def __init__(self, output: IO[str]) -> None:
        self._output = output

    def event(self, output: EventOutput) -> None:
        self._write(output.record)

    def process_span(self, span: ProcessSpan) -> None:
        exec = span.attribution.exec
        self._write(
            {
                "type": PROCESS_SPAN_TYPE,
                "inspect.sample.uuid": span.sample_uuid,
                "inspect.attribution": span.attribution.attribution,
                "inspect.span.id": exec.span_id if exec else None,
                "inspect.exec.marker": exec.marker if exec else None,
                "exec_id": span.process.exec_id,
                "pid": span.process.pid,
                "binary": span.process.binary,
                "start": span.start,
                "end": span.end,
                "ended_by": span.ended_by,
            }
        )

    def root_missing(self, output: RootMissingOutput) -> None:
        self._write(output.record)

    def close(self) -> None:
        self._output.flush()

    def _write(self, record: dict[str, Any]) -> None:
        self._output.write(json.dumps(record) + "\n")
        self._output.flush()


class MultiSink:
    """Passes the output to several sinks."""

    def __init__(self, sinks: Sequence[RecordSink]) -> None:
        self._sinks = sinks

    def event(self, output: EventOutput) -> None:
        for sink in self._sinks:
            sink.event(output)

    def process_span(self, span: ProcessSpan) -> None:
        for sink in self._sinks:
            sink.process_span(span)

    def root_missing(self, output: RootMissingOutput) -> None:
        for sink in self._sinks:
            sink.root_missing(output)

    def close(self) -> None:
        for sink in self._sinks:
            sink.close()


class _Item(NamedTuple):
    """An item for the worker, from a reader thread."""

    kind: Literal["event", "message", "invalid", "source_end", "stdin_end"]
    line: str = ""
    message: ParentMessage | None = None


class _Progress:
    """The worker's progress, written only by the worker and read by the stdin reader.

    Each field is replaced by a single assignment, which is atomic under the
    GIL, so the reader needs no lock. It may see the two fields from slightly
    different moments, which a heartbeat tolerates.
    """

    def __init__(self) -> None:
        self.processed = 0
        """Items handled: events, messages and invalid lines."""
        self.last_event_ns: int | None = None
        """Tetragon's timestamp of the latest event handled."""


class _Output:
    """Writes messages to Inspect from the worker and from the stdin reader."""

    def __init__(self, stdout: IO[str]) -> None:
        self._stdout = stdout
        # Two threads write; the lock keeps their lines whole.
        self._lock = threading.Lock()

    def send(self, message: BaseModel) -> None:
        with self._lock:
            self._stdout.write(encode(message))
            self._stdout.flush()


def run_child(
    source_command: list[str],
    sink: RecordSink,
    *,
    stdin: IO[str],
    stdout: IO[str],
    tick_interval: float = 0.2,
    stats_interval: float = 5.0,
    ready_wait: float = 1.0,
    correlator: LiveCorrelator | None = None,
) -> int:
    """Correlate until Inspect sends `shutdown` or closes stdin.

    The calling thread is the worker: it takes events and messages off a queue
    and does all the attribution and export. Reader threads fill the queue;
    the stdin reader answers heartbeats itself, with the worker's progress, so
    a busy worker isn't mistaken for a stuck one. `shutdown` is queued, so the
    worker handles everything read before it.

    Args:
        source_command: Command that writes Tetragon's events as JSON lines.
        sink: Receives the correlator's output.
        stdin: Messages from Inspect.
        stdout: Messages to Inspect.
        tick_interval: Seconds between `LiveCorrelator.tick()` calls.
        stats_interval: Seconds between `stats` messages.
        ready_wait: Seconds to wait for the first event before sending `ready`.
        correlator: The correlator to use; by default, one writing to `sink`.

    Returns:
        0 after a shutdown, 1 if Tetragon's event stream ended.
    """
    correlator = correlator or LiveCorrelator(sink)
    items: queue.Queue[_Item] = queue.Queue()
    progress = _Progress()
    output = _Output(stdout)
    # The source's stdin stays open while this process runs; see `events_command()`.
    source = subprocess.Popen(
        source_command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert source.stdout is not None
    _start_thread(_read_source, "correlator-event-reader", source.stdout, items)
    _start_thread(
        _read_stdin, "correlator-message-reader", stdin, items, progress, output
    )
    logger.info(f"Reading Tetragon events with: {' '.join(source_command)}")
    # Ready once the stream delivers its first event, or after a wait, since
    # Tetragon may have nothing to report.
    ready_at: float | None = time.monotonic() + ready_wait

    exit_code = 0
    next_tick = time.monotonic()
    next_stats = next_tick + stats_interval
    try:
        while True:
            try:
                item: _Item | None = items.get(timeout=tick_interval)
            except queue.Empty:
                item = None
            if ready_at is not None and (
                (item is not None and item.kind == "event")
                or time.monotonic() >= ready_at
            ):
                output.send(Ready())
                ready_at = None
            if item is not None:
                if item.kind == "event":
                    parsed = parse_events([item.line])
                    for event in parsed.events:
                        correlator.event(event)
                        if event.time is not None and (
                            progress.last_event_ns is None
                            or event.time > progress.last_event_ns
                        ):
                            progress.last_event_ns = event.time
                    correlator.counts.update(
                        {f"skipped {k}": n for k, n in parsed.skipped.items()}
                    )
                elif item.kind == "message":
                    assert item.message is not None
                    if not _handle(correlator, item.message):
                        break
                elif item.kind == "invalid":
                    logger.warning(f"Invalid message from Inspect: {item.line[:200]!r}")
                    correlator.counts["invalid_messages"] += 1
                elif item.kind == "stdin_end":
                    break
                elif item.kind == "source_end":
                    logger.error(
                        f"Tetragon's event stream ended (exit code {source.poll()})."
                    )
                    exit_code = 1
                    break
                progress.processed += 1
            now = time.monotonic()
            if now >= next_tick:
                correlator.tick(caught_up=items.empty())
                _send_finalized(correlator, output)
                next_tick = now + tick_interval
            if now >= next_stats:
                counts = dict(
                    correlator.counts,
                    held_events=correlator.held_events,
                    queue_depth=items.qsize(),
                )
                output.send(Stats(counts=counts))
                next_stats = now + stats_interval
    finally:
        correlator.close()
        _stop_source(source)
    _send_finalized(correlator, output)
    output.send(Stats(counts=dict(correlator.counts)))
    return exit_code


def _send_finalized(correlator: LiveCorrelator, output: "_Output") -> None:
    for sample_uuid in correlator.take_finalized():
        output.send(SampleFinalized(sample_uuid=sample_uuid))


def _stop_source(source: "subprocess.Popen[str]") -> None:
    assert source.stdin is not None
    try:
        source.stdin.close()
    except OSError:
        pass
    try:
        source.wait(timeout=2)
        return
    except subprocess.TimeoutExpired:
        source.terminate()
    try:
        source.wait(timeout=5)
    except subprocess.TimeoutExpired:
        source.kill()
        source.wait()


def _handle(correlator: LiveCorrelator, message: ParentMessage) -> bool:
    """Apply one message from Inspect. Returns `False` for `shutdown`."""
    match message:
        case ExecRegistration():
            correlator.register(message)
        case ExecStarted():
            correlator.exec_started(message)
        case ExecFinished():
            correlator.exec_finished(message)
        case ContainerKnown():
            correlator.container(message.container_id, message.sample_uuid)
        case SampleStarted():
            correlator.sample_started(message.sample_uuid)
        case SampleEnded():
            correlator.sample_ended(message.sample_uuid)
        case Shutdown():
            return False
    return True


def _read_source(stream: IO[str], items: "queue.Queue[_Item]") -> None:
    for line in stream:
        items.put(_Item("event", line))
    items.put(_Item("source_end"))


def _read_stdin(
    stream: IO[str],
    items: "queue.Queue[_Item]",
    progress: _Progress,
    output: _Output,
) -> None:
    for line in stream:
        try:
            message = decode_parent_message(line)
        except ValueError:
            items.put(_Item("invalid", line))
            continue
        if isinstance(message, HeartbeatRequest):
            output.send(
                Heartbeat(
                    seq=message.seq,
                    processed=progress.processed,
                    last_event_ns=progress.last_event_ns,
                    queue_depth=items.qsize(),
                )
            )
        else:
            items.put(_Item("message", message=message))
    items.put(_Item("stdin_end"))


def _start_thread(target: Callable[..., None], name: str, *args: Any) -> None:
    threading.Thread(target=target, args=args, name=name, daemon=True).start()
