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
from typing import IO, Callable, NamedTuple

from pydantic import BaseModel

from .._registrations import ExecFinished, ExecRegistration, ExecStarted
from ._protocol import (
    ChildMessage,
    ContainerKnown,
    ParentMessage,
    Ready,
    SampleEnded,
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
        threading.Thread(
            target=self._write, args=(stdin,), name=name, daemon=True
        ).start()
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

    def _write(self, stdin: IO[str]) -> None:
        try:
            while (line := self._outbox.get()) is not None:
                stdin.write(line)
                stdin.flush()
            stdin.close()
        except (OSError, ValueError):
            # The child exited or its stdin was closed; its exit is handled
            # through stdout.
            pass

    def _read_stdout(self, stdout: IO[str], inbox: "queue.Queue[_Item]") -> None:
        for line in stdout:
            inbox.put(_ChildLine(self.generation, line))
        inbox.put(_ChildExited(self.generation))

    def _read_stderr(self, stderr: IO[str]) -> None:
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
    so events from while no child was reading are missed.
    """

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT,
        restart_delays: tuple[float, ...] = DEFAULT_RESTART_DELAYS,
        max_restarts: int = DEFAULT_MAX_RESTARTS,
        clock: Callable[[], float] = time.monotonic,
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
            clock: Seconds, for restart delays.
        """
        self._command = command
        self._env = env
        self._shutdown_timeout = shutdown_timeout
        self._restart_delays = restart_delays
        self._max_restarts = max_restarts
        self._clock = clock
        self.restarts = 0
        self.failed = False
        """Whether the restart limit was reached."""
        self._restart_at: float | None = None
        self._samples: dict[str, int] = {}
        """Running samples, with their start times in nanoseconds since the epoch."""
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
        if self._restart_at is None:
            return None
        return max(0.0, self._restart_at - self._clock())

    def _on_timer(self) -> None:
        if self._restart_at is not None and self._clock() >= self._restart_at:
            self._restart_at = None
            self._restart()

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
                self._samples.setdefault(message.sample_uuid, time.time_ns())
            case SampleEnded():
                uuid = message.sample_uuid
                self._samples.pop(uuid, None)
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

    def _spawn(self) -> _Child:
        self._generation += 1
        child = _Child(self._command, self._generation, self._inbox, self._env)
        logger.info(f"Started the correlator (PID {child.process.pid}).")
        return child

    def _child_message(self, message: ChildMessage) -> None:
        match message:
            case Ready():
                self._ready.set()
            case Stats():
                self.last_stats = message.counts

    def _child_exited(self, child: _Child) -> None:
        code = _wait(child.process, self._shutdown_timeout)
        self._child = None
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
        child, self._child = self._child, None
        if child is None:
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
        logger.info(f"The correlator stopped with code {code}: {self.last_stats}")


def _wait(process: "subprocess.Popen[str]", timeout: float) -> int:
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
