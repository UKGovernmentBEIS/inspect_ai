"""Runs the live correlator as a child process of Inspect, from a thread.

The supervisor doesn't use the eval's event loop, so it works the same under
asyncio and trio. Registrations and sample start and end messages reach it
through a `queue.Queue` (its inbox), which also carries the child's stdout
lines from a reader thread; the supervisor thread owns all other state.
"""

import logging
import queue
import subprocess
import threading
import time
from logging import getLogger
from typing import IO, Callable, Literal, NamedTuple, Protocol

from pydantic import BaseModel

from .._registrations import ExecFinished, ExecRegistration, ExecStarted
from ._live import DEFAULT_HOLD
from ._protocol import (
    ChildMessage,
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
    decode_child_message,
    encode,
)

logger = getLogger(__name__)

DEFAULT_SHUTDOWN_TIMEOUT = 10.0
DEFAULT_RESTART_DELAYS = (1.0, 2.0, 4.0, 8.0)
"""Seconds before each restart; the last applies to any later ones."""
DEFAULT_MAX_RESTARTS = 5
DEFAULT_HEARTBEAT_INTERVAL = 5.0
DEFAULT_HEARTBEAT_MISSES = 3
DEFAULT_STALL_TIMEOUT = 15.0
"""Seconds with a backlog and no item processed before a child counts as stuck.

Three heartbeat intervals, as for a child that doesn't answer. The worker
handles an item in milliseconds, and its exports only queue spans and log
records for the batch processors' threads, so this long without progress
means it won't recover.
"""
_WRITER_JOIN_TIMEOUT = 2.0


GapReason = Literal["correlator_exited", "correlator_restart_limit"]


class GapExporter(Protocol):
    """Records a period in which no correlator read Tetragon's events."""

    def gap(
        self, sample_uuid: str, start_ns: int, end_ns: int, reason: GapReason
    ) -> None:
        """Record a gap. Must not block, since it runs on the supervisor's thread."""
        ...

    def close(self) -> None:
        """Export what is left and release resources, in bounded time."""
        ...


class _ChildLine(NamedTuple):
    generation: int
    line: str


class _ChildExited(NamedTuple):
    """The child's stdout ended."""

    generation: int


class _Stop(NamedTuple):
    pass


class _InFlight(NamedTuple):
    registration: ExecRegistration
    starts: list[ExecStarted]


class _Ended(NamedTuple):
    """A sample that has ended, whose state the child hasn't finalized yet."""

    start_ns: int
    end_ns: int


_Item = ParentMessage | _ChildLine | _ChildExited | _Stop


class _Child:
    """One run of the child process, with threads for its stdin, stdout and stderr."""

    def __init__(
        self,
        command: list[str],
        generation: int,
        inbox: "queue.Queue[_Item]",
        env: dict[str, str] | None,
    ) -> None:
        self.generation = generation
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        # Lines for the child's stdin, written by their own thread so a child
        # that stops reading blocks only that thread.
        self._outbox: queue.Queue[str | None] = queue.Queue()
        assert self.process.stdin and self.process.stdout and self.process.stderr
        name = f"correlator-{generation}"
        stdin, stdout, stderr = (
            self.process.stdin,
            self.process.stdout,
            self.process.stderr,
        )
        self._writer = threading.Thread(
            target=self._write, args=(stdin,), name=name, daemon=True
        )
        self._writer.start()
        threading.Thread(
            target=self._read_stdout, args=(stdout, inbox), name=name, daemon=True
        ).start()
        threading.Thread(
            target=self._read_stderr, args=(stderr,), name=name, daemon=True
        ).start()

    def send(self, message: BaseModel) -> None:
        self._outbox.put(encode(message))

    def close_stdin(self) -> None:
        self._outbox.put(None)

    def close(self) -> None:
        """Close the child's stdin and end its writer thread. Call once it has exited.

        The reader threads end, and close their streams, at end of file.
        """
        self.close_stdin()
        self._writer.join(timeout=_WRITER_JOIN_TIMEOUT)

    def _write(self, stdin: IO[str]) -> None:
        try:
            while (line := self._outbox.get()) is not None:
                stdin.write(line)
                stdin.flush()
        except (OSError, ValueError):
            # The child exited or its stdin was closed; its exit is handled
            # through stdout.
            pass
        finally:
            try:
                stdin.close()
            except OSError:
                pass

    def _read_stdout(self, stdout: IO[str], inbox: "queue.Queue[_Item]") -> None:
        with stdout:
            for line in stdout:
                inbox.put(_ChildLine(self.generation, line))
        inbox.put(_ChildExited(self.generation))

    def _read_stderr(self, stderr: IO[str]) -> None:
        # Ends when the child and any processes that inherited its stderr,
        # such as the `docker exec` client, have exited.
        with stderr:
            for line in stderr:
                level_name, _, message = line.rstrip("\n").partition(" ")
                level = logging.getLevelName(level_name)
                if not isinstance(level, int):
                    level, message = logging.INFO, line.rstrip("\n")
                logger.log(level, f"Correlator: {message}")


class CorrelatorSupervisor:
    """Runs the correlator child, passes it Inspect's messages, and restarts it.

    When the child exits, it is restarted after a delay that doubles each time,
    up to `max_restarts` times per run. A new child gets the running samples,
    their known containers, and the registrations of execs that haven't
    finished, since it starts with no state. Tetragon's stream doesn't replay,
    so events from while no child was reading are missed. That period is a
    gap: for each sample running during it, the gap exporter gets its start
    (the Tetragon timestamp of the last event the old child reported
    processing, or its start) and end (when the new child is
    reading, or the sample ended), and the sample's telemetry is incomplete.

    A child that is alive but stuck is detected by heartbeats, which its stdin
    reader answers at once with the worker's progress. One is requested every
    `heartbeat_interval` seconds. The child is killed and restarted when
    `heartbeat_misses` requests in a row go unanswered (the process is wedged),
    or when answers show items waiting and none processed for `stall_timeout`
    seconds (the worker is stuck). A child that processes items is kept
    however long its queue grows.
    """

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT,
        restart_delays: tuple[float, ...] = DEFAULT_RESTART_DELAYS,
        max_restarts: int = DEFAULT_MAX_RESTARTS,
        gap_exporter: GapExporter | None = None,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        heartbeat_misses: int = DEFAULT_HEARTBEAT_MISSES,
        stall_timeout: float = DEFAULT_STALL_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        wall_clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        """Create a supervisor. Nothing starts until `start()`.

        Args:
            command: Runs the child, e.g. `python -m inspect_ai._telemetry.correlator live`.
            env: The child's environment; Inspect's by default.
            shutdown_timeout: Seconds the child has to exit after `shutdown`
                before it is killed.
            restart_delays: Seconds before each restart; the last value applies
                to any later restarts.
            max_restarts: Restarts allowed per run.
            gap_exporter: Receives gaps; they are only logged without one. The
                supervisor closes it when it stops.
            heartbeat_interval: Seconds between heartbeat requests.
            heartbeat_misses: Unanswered requests in a row after which the child
                is killed.
            stall_timeout: Seconds with items waiting and none processed after
                which the child is killed.
            clock: Seconds, for restart delays and heartbeats.
            wall_clock_ns: Nanoseconds since the epoch, for gaps.
        """
        self._command = command
        self._env = env
        self._shutdown_timeout = shutdown_timeout
        self._restart_delays = restart_delays
        self._max_restarts = max_restarts
        self._clock = clock
        self._wall_clock_ns = wall_clock_ns
        self._gap_exporter = gap_exporter
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_misses = heartbeat_misses
        self._stall_timeout = stall_timeout
        self._next_heartbeat: float | None = None
        self._heartbeat_seq = 0
        self._unanswered = 0
        self._processed = 0
        self._progress_at = 0.0
        """When the child last processed an item or had none waiting."""
        self._last_event_ns: int | None = None
        """Tetragon's timestamp of the latest event the child reported processing."""
        self.queue_depth = 0
        """Items waiting in the child, from its latest heartbeat."""
        self.stuck_kills = 0
        self._gap_start: int | None = None
        """When the current gap started, while there is one."""
        self._spawned_ns = 0
        self._incomplete: set[str] = set()
        """Samples that were running during a gap."""
        self.restarts = 0
        self.readies = 0
        """Children that reported they were reading events."""
        self.failed = False
        """Whether the restart limit was reached."""
        self._restart_at: float | None = None
        self._samples: dict[str, int] = {}
        """Running samples, with their start times in nanoseconds since the epoch."""
        self._ended: dict[str, _Ended] = {}
        """Ended samples whose state the child still has."""
        self._containers: dict[str, str] = {}
        """Sample UUID by container ID, for running samples."""
        self._inflight: dict[str, _InFlight] = {}
        """Records of execs that haven't finished, by marker."""
        self._inbox: queue.Queue[_Item] = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, name="correlator-supervisor", daemon=True
        )
        self._ready = threading.Event()
        self._child: _Child | None = None
        self._generation = 0
        self.last_stats: dict[str, int] = {}

    def start(self) -> None:
        """Start the child and the supervisor thread."""
        self._thread.start()

    def wait_ready(self, timeout: float) -> bool:
        """Wait until the first child reports that it's reading events."""
        return self._ready.wait(timeout)

    def send(self, message: ParentMessage) -> None:
        """Queue a message for the child. Safe to call from any thread."""
        self._inbox.put(message)

    def stop(self) -> None:
        """Shut the child down and wait for the supervisor thread to end."""
        if self._thread.is_alive():
            self._inbox.put(_Stop())
            self._thread.join()

    def sample_complete(self, sample_uuid: str) -> bool:
        """Whether no gap has affected the sample's process telemetry so far.

        At the sample's end this is provisional: the child keeps the sample's
        state for a grace period, and if it exits before finalizing the
        sample, a gap is recorded then, with `inspect.telemetry.complete`
        set to `false` on the `telemetry_gap` span.

        Called from the eval's thread. Each read is of one attribute or one set
        membership, which is atomic under the GIL, so no lock is needed.
        """
        return not (
            self.failed
            or self._gap_start is not None
            or sample_uuid in self._incomplete
        )

    @property
    def child_pid(self) -> int | None:
        """PID of the current child, or `None` while none runs."""
        child = self._child
        return child.process.pid if child is not None else None

    def _run(self) -> None:
        self._child = self._spawn()
        while True:
            try:
                item = self._inbox.get(timeout=self._timeout())
            except queue.Empty:
                self._on_timer()
                continue
            match item:
                case _Stop():
                    self._shut_down()
                    return
                case _ChildLine(generation=generation, line=line):
                    if self._child is not None and generation == self._child.generation:
                        message = decode_child_message(line)
                        if message is None:
                            logger.debug(f"Correlator: discarded line {line[:200]!r}")
                        else:
                            self._child_message(message)
                case _ChildExited(generation=generation):
                    if self._child is not None and generation == self._child.generation:
                        self._child_exited(self._child)
                case _:
                    self._track(item)
                    if self._child is not None:
                        self._child.send(item)
            self._on_timer()

    def _timeout(self) -> float | None:
        deadlines = [
            d for d in (self._restart_at, self._next_heartbeat) if d is not None
        ]
        if not deadlines:
            return None
        return max(0.0, min(deadlines) - self._clock())

    def _on_timer(self) -> None:
        now = self._clock()
        if self._restart_at is not None and now >= self._restart_at:
            self._restart_at = None
            self._restart()
        child = self._child
        if child is None or self._next_heartbeat is None or now < self._next_heartbeat:
            return
        if self._unanswered >= self._heartbeat_misses:
            self._kill_stuck(child, f"didn't answer {self._unanswered} heartbeats")
            return
        self._heartbeat_seq += 1
        self._unanswered += 1
        child.send(HeartbeatRequest(seq=self._heartbeat_seq))
        self._next_heartbeat = now + self._heartbeat_interval

    def _track(self, message: ParentMessage) -> None:
        """Keep what a restarted child needs to know."""
        match message:
            case ExecRegistration(sample_uuid=sample_uuid) if sample_uuid is not None:
                self._inflight[message.marker] = _InFlight(message, [])
            case ExecStarted():
                inflight = self._inflight.get(message.marker)
                if inflight is not None:
                    inflight.starts.append(message)
                    sample_uuid = inflight.registration.sample_uuid
                    if sample_uuid is not None:
                        self._containers[message.container_id] = sample_uuid
            case ExecFinished():
                self._inflight.pop(message.marker, None)
            case ContainerKnown():
                self._containers[message.container_id] = message.sample_uuid
            case SampleStarted():
                self._samples.setdefault(message.sample_uuid, self._wall_clock_ns())
            case SampleEnded():
                uuid = message.sample_uuid
                start_ns = self._samples.pop(uuid, None)
                if start_ns is not None:
                    end_ns = self._wall_clock_ns()
                    if self._gap_start is not None:
                        self._record_gap(uuid, max(self._gap_start, start_ns), end_ns)
                    else:
                        # The child holds events and process spans until it
                        # finalizes the sample, after a grace period.
                        self._ended[uuid] = _Ended(start_ns, end_ns)
                self._containers = {
                    c: s for c, s in self._containers.items() if s != uuid
                }
                self._inflight = {
                    m: i
                    for m, i in self._inflight.items()
                    if i.registration.sample_uuid != uuid
                }

    def _restart(self) -> None:
        self.restarts += 1
        child = self._spawn()
        self._child = child
        for sample_uuid in self._samples:
            child.send(SampleStarted(sample_uuid=sample_uuid))
        for container_id, sample_uuid in self._containers.items():
            child.send(
                ContainerKnown(container_id=container_id, sample_uuid=sample_uuid)
            )
        for inflight in self._inflight.values():
            child.send(inflight.registration)
            for start in inflight.starts:
                child.send(start)

    def _record_gap(self, sample_uuid: str, start_ns: int, end_ns: int) -> None:
        self._incomplete.add(sample_uuid)
        reason: GapReason = (
            "correlator_restart_limit" if self.failed else "correlator_exited"
        )
        logger.warning(
            f"Process telemetry for sample {sample_uuid} has a gap of "
            f"{(end_ns - start_ns) / 1e9:.1f} s ({reason})."
        )
        if self._gap_exporter is not None:
            try:
                self._gap_exporter.gap(sample_uuid, start_ns, end_ns, reason)
            except Exception as ex:
                logger.warning(f"Exporting a correlator gap failed: {ex!r}")

    def _close_gap(self) -> None:
        assert self._gap_start is not None
        end_ns = self._wall_clock_ns()
        for sample_uuid, start_ns in self._samples.items():
            self._record_gap(sample_uuid, max(self._gap_start, start_ns), end_ns)
        self._gap_start = None

    def _lose_ended(self) -> None:
        """Record gaps for ended samples whose state was lost with the child.

        What the child hadn't emitted is lost: events in the holding area, which
        are at most `DEFAULT_HOLD` seconds older than the last event it reported
        processing, and spans of processes still running at the sample's end.
        """
        lost_from = self._last_processed_ns() - round(DEFAULT_HOLD * 1e9)
        for sample_uuid, ended in self._ended.items():
            start_ns = max(ended.start_ns, min(lost_from, ended.end_ns))
            self._record_gap(sample_uuid, start_ns, ended.end_ns)
        self._ended.clear()

    def _last_processed_ns(self) -> int:
        """When the current child's records may stop being complete."""
        return (
            self._last_event_ns if self._last_event_ns is not None else self._spawned_ns
        )

    def _kill_stuck(self, child: _Child, reason: str) -> None:
        logger.warning(
            f"The correlator (PID {child.process.pid}) {reason}. Killing it."
        )
        self.stuck_kills += 1
        self._next_heartbeat = None
        # Its stdout then ends, and it is restarted like a child that exited.
        child.process.kill()

    def _spawn(self) -> _Child:
        self._generation += 1
        self._spawned_ns = self._wall_clock_ns()
        child = _Child(self._command, self._generation, self._inbox, self._env)
        self._unanswered = 0
        self._processed = 0
        self._progress_at = self._clock()
        self._last_event_ns = None
        self.queue_depth = 0
        self._next_heartbeat = self._clock() + self._heartbeat_interval
        logger.info(f"Started the correlator (PID {child.process.pid}).")
        return child

    def _child_message(self, message: ChildMessage) -> None:
        match message:
            case Ready():
                if self._gap_start is not None:
                    self._close_gap()
                self.readies += 1
                self._ready.set()
            case Heartbeat():
                self._heartbeat(message)
            case SampleFinalized():
                self._ended.pop(message.sample_uuid, None)
            case Stats():
                self.last_stats = message.counts

    def _heartbeat(self, message: Heartbeat) -> None:
        self._unanswered = 0
        self.queue_depth = message.queue_depth
        if message.last_event_ns is not None:
            self._last_event_ns = message.last_event_ns
        now = self._clock()
        if message.processed != self._processed or message.queue_depth == 0:
            self._processed = message.processed
            self._progress_at = now
        elif (
            now - self._progress_at >= self._stall_timeout
            and self._child is not None
            and self._next_heartbeat is not None
        ):
            self._kill_stuck(
                self._child,
                f"processed nothing for {now - self._progress_at:.0f} s with "
                f"{message.queue_depth} items waiting",
            )

    def _child_exited(self, child: _Child) -> None:
        code = _wait(child.process, self._shutdown_timeout)
        child.close()
        self._child = None
        self._next_heartbeat = None
        # Events after the last one the child reported processing may not have
        # been processed or exported, so the gap starts there.
        if self._gap_start is None:
            self._gap_start = self._last_processed_ns()
        self._lose_ended()
        if self.restarts >= self._max_restarts:
            self.failed = True
            logger.warning(
                f"The correlator exited with code {code} and has been restarted "
                f"{self.restarts} times, the limit. It won't be restarted, and "
                "process telemetry for the rest of the run is incomplete."
            )
            return
        delay = self._restart_delays[min(self.restarts, len(self._restart_delays) - 1)]
        self._restart_at = self._clock() + delay
        logger.warning(
            f"The correlator exited with code {code}. Restarting it in {delay:g} s "
            f"(restart {self.restarts + 1} of {self._max_restarts})."
        )

    def _shut_down(self) -> None:
        try:
            self._stop_child()
        finally:
            if self._gap_exporter is not None:
                try:
                    self._gap_exporter.close()
                except Exception as ex:
                    logger.warning(
                        f"Closing the correlator gap exporter failed: {ex!r}"
                    )

    def _stop_child(self) -> None:
        child, self._child = self._child, None
        if self._gap_start is not None:
            self._close_gap()
        else:
            # The child finalizes running samples too when it shuts down.
            end_ns = self._wall_clock_ns()
            for sample_uuid, start_ns in self._samples.items():
                self._ended[sample_uuid] = _Ended(start_ns, end_ns)
        self._samples.clear()
        if child is None:
            self._lose_ended()
            return
        child.send(Shutdown())
        child.close_stdin()
        code = _wait(child.process, self._shutdown_timeout)
        # The child's final stats arrive after `shutdown`.
        while True:
            try:
                item = self._inbox.get(timeout=1)
            except queue.Empty:
                break
            if isinstance(item, _ChildExited) and item.generation == child.generation:
                break
            if isinstance(item, _ChildLine) and item.generation == child.generation:
                message = decode_child_message(item.line)
                if message is not None:
                    self._child_message(message)
        child.close()
        self._lose_ended()
        logger.info(f"The correlator stopped with code {code}: {self.last_stats}")


def _wait(process: "subprocess.Popen[str]", timeout: float) -> int:
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
