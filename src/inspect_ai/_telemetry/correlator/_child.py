"""The live correlator's process: reads Inspect's messages and Tetragon's events.

Two reader threads put lines on one queue, and the main thread does all the
work, so a heartbeat is answered only when the main thread has caught up with
the lines queued before it.
"""

import json
import queue
import subprocess
import threading
import time
from logging import getLogger
from typing import IO, Any, Literal, Sequence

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
    Ready,
    SampleEnded,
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

    def flush(self) -> None:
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

    def flush(self) -> None:
        for sink in self._sinks:
            sink.flush()


_Line = tuple[Literal["event", "message", "source_end", "stdin_end"], str]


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
    # Carries lines from the reader threads to this thread, which owns all state.
    lines: queue.Queue[_Line] = queue.Queue()
    # The source's stdin stays open while this process runs; see `events_command()`.
    source = subprocess.Popen(
        source_command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert source.stdout is not None
    _start_reader(source.stdout, "event", "source_end", lines)
    _start_reader(stdin, "message", "stdin_end", lines)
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
                kind, line = lines.get(timeout=tick_interval)
            except queue.Empty:
                kind, line = None, ""
            if ready_at is not None and (
                kind == "event" or time.monotonic() >= ready_at
            ):
                _send(stdout, Ready())
                ready_at = None
            if kind == "event":
                parsed = parse_events([line])
                for event in parsed.events:
                    correlator.event(event)
                correlator.counts.update(
                    {f"skipped {k}": n for k, n in parsed.skipped.items()}
                )
            elif kind == "message":
                if not _handle(correlator, line, stdout):
                    break
            elif kind == "stdin_end":
                break
            elif kind == "source_end":
                logger.error(
                    f"Tetragon's event stream ended (exit code {source.poll()})."
                )
                exit_code = 1
                break
            now = time.monotonic()
            if now >= next_tick:
                correlator.tick()
                next_tick = now + tick_interval
            if now >= next_stats:
                counts = dict(correlator.counts, held_events=correlator.held_events)
                _send(stdout, Stats(counts=counts))
                next_stats = now + stats_interval
    finally:
        correlator.close()
        _stop_source(source)
    _send(stdout, Stats(counts=dict(correlator.counts)))
    return exit_code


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


def _handle(correlator: LiveCorrelator, line: str, stdout: IO[str]) -> bool:
    """Apply one message from Inspect. Returns `False` for `shutdown`."""
    try:
        message = decode_parent_message(line)
    except ValueError as ex:
        logger.warning(str(ex))
        correlator.counts["invalid_messages"] += 1
        return True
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
        case HeartbeatRequest():
            _send(stdout, Heartbeat(seq=message.seq))
        case Shutdown():
            return False
    return True


def _start_reader(
    stream: IO[str],
    kind: Literal["event", "message"],
    end: Literal["source_end", "stdin_end"],
    lines: "queue.Queue[_Line]",
) -> None:
    def read() -> None:
        for line in stream:
            lines.put((kind, line))
        lines.put((end, ""))

    threading.Thread(target=read, name=f"correlator-{kind}-reader", daemon=True).start()


def _send(stdout: IO[str], message: BaseModel) -> None:
    stdout.write(encode(message))
    stdout.flush()
