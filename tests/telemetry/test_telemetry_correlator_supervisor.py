"""The correlator's startup checks and its supervisor."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple

import anyio
import pytest
from opentelemetry.sdk._logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from inspect_ai import Task, eval
from inspect_ai._telemetry._context import ExecContext
from inspect_ai._telemetry._ids import otel_sample_span_id
from inspect_ai._telemetry._registrations import (
    ExecFinished,
    ExecRegistration,
    ExecStarted,
    exec_finished,
    register_exec,
)
from inspect_ai._telemetry._settings import (
    AGENT_TELEMETRY_ENV,
    CORRELATOR_ENV,
    EXEC_REGISTRATIONS_ENV,
)
from inspect_ai._telemetry.correlator import _hooks as correlator_hooks
from inspect_ai._telemetry.correlator._export import CLOSE_TIMEOUT, OTelGapExporter
from inspect_ai._telemetry.correlator._protocol import SampleEnded, SampleStarted
from inspect_ai._telemetry.correlator._source import TETRAGON_SOURCE_ENV
from inspect_ai._telemetry.correlator._supervisor import CorrelatorSupervisor
from inspect_ai._telemetry.otel._exporter import SampleTraceExporter
from inspect_ai._telemetry.otel._mapping import SampleIds
from inspect_ai._telemetry.otel._setup import HARNESS_EMITTER, Processors, Providers
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.dataset import Sample
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import ExecResult

# Startup checks. Each must stop the run before any sample starts.


@pytest.fixture
def correlator_settings(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Settings under which every check passes; returns the commands run."""
    monkeypatch.setenv(CORRELATOR_ENV, "1")
    monkeypatch.setenv(AGENT_TELEMETRY_ENV, "1")
    monkeypatch.setenv("INSPECT_DOCKER_EXEC", "api")
    monkeypatch.delenv(TETRAGON_SOURCE_ENV, raising=False)
    commands: list[list[str]] = []

    async def endpoint() -> str:
        return "/var/run/docker.sock"

    async def tetra(command: list[str], **kwargs: Any) -> ExecResult[str]:
        commands.append(command)
        return ExecResult(True, 0, "Health Status: running\n", "")

    monkeypatch.setattr(correlator_hooks, "docker_endpoint", endpoint)
    monkeypatch.setattr(correlator_hooks, "subprocess", tetra)
    return commands


def run_eval(tmp_path: Path) -> list[str]:
    """Run a one-sample eval; return the UUIDs of the samples that started."""
    started: list[str] = []

    @solver
    def record_start() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            started.append(state.uuid)
            return state

        return solve

    task = Task(dataset=[Sample(input="x")], solver=record_start())
    eval(task, model="mockllm/model", log_dir=str(tmp_path / "logs"))
    return started


async def test_the_checks_pass_with_all_prerequisites(
    correlator_settings: list[list[str]],
) -> None:
    assert await correlator_hooks.check_correlator_prerequisites() == (
        "docker-exec:tetragon"
    )
    assert correlator_settings == [["docker", "exec", "tetragon", "tetra", "status"]]


def test_correlator_without_agent_telemetry_stops_the_run(
    correlator_settings: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(AGENT_TELEMETRY_ENV)
    started: list[str] = []
    with pytest.raises(PrerequisiteError) as excinfo:
        started = run_eval(tmp_path)
    assert f"{CORRELATOR_ENV} is set, but {AGENT_TELEMETRY_ENV} isn't" in str(
        excinfo.value.message
    )
    assert started == []


@pytest.mark.parametrize("value", [None, "cli"])
def test_correlator_on_the_cli_exec_path_stops_the_run(
    correlator_settings: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv("INSPECT_DOCKER_EXEC")
    else:
        monkeypatch.setenv("INSPECT_DOCKER_EXEC", value)
    started: list[str] = []
    with pytest.raises(PrerequisiteError) as excinfo:
        started = run_eval(tmp_path)
    message = str(excinfo.value.message)
    assert "INSPECT_DOCKER_EXEC is 'cli'" in message
    assert "Set INSPECT_DOCKER_EXEC=api" in message
    assert started == []


def test_correlator_without_a_unix_socket_endpoint_stops_the_run(
    correlator_settings: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def no_socket() -> None:
        return None

    monkeypatch.setattr(correlator_hooks, "docker_endpoint", no_socket)
    started: list[str] = []
    with pytest.raises(PrerequisiteError) as excinfo:
        started = run_eval(tmp_path)
    assert "isn't a Unix socket" in str(excinfo.value.message)
    assert started == []


@pytest.mark.parametrize(
    "outcome",
    [
        ExecResult(
            False, 1, "", "Error response from daemon: No such container: tetragon"
        ),
        ExecResult(True, 0, "Health Status: starting\n", ""),
        FileNotFoundError("docker"),
        TimeoutError(),
    ],
)
def test_correlator_without_a_readable_tetragon_source_stops_the_run(
    correlator_settings: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcome: ExecResult[str] | Exception,
) -> None:
    async def tetra(command: list[str], **kwargs: Any) -> ExecResult[str]:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(correlator_hooks, "subprocess", tetra)
    started: list[str] = []
    with pytest.raises(PrerequisiteError) as excinfo:
        started = run_eval(tmp_path)
    message = str(excinfo.value.message)
    assert "Tetragon can't be reached" in message
    assert "`docker exec tetragon tetra status` failed" in message
    if isinstance(outcome, ExecResult) and outcome.stderr:
        assert "No such container" in message
    assert started == []


def test_an_invalid_tetragon_source_stops_the_run(
    correlator_settings: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(TETRAGON_SOURCE_ENV, "tetragon")
    started: list[str] = []
    with pytest.raises(PrerequisiteError) as excinfo:
        started = run_eval(tmp_path)
    assert f"{TETRAGON_SOURCE_ENV} must be" in str(excinfo.value.message)
    assert started == []


def test_correlator_without_the_telemetry_extra_stops_the_run(
    correlator_settings: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(correlator_hooks, "exporter_installed", lambda: False)
    started: list[str] = []
    with pytest.raises(PrerequisiteError) as excinfo:
        started = run_eval(tmp_path)
    assert "pip install inspect_ai[telemetry]" in str(excinfo.value.message)
    assert started == []


# The supervisor, with a stub child. Its behavior in each run comes from
# plan.json in its directory: one mode per run, the last repeating.

STUB = r"""
import json, pathlib, sys, time

directory = pathlib.Path(sys.argv[1])
plan = json.loads((directory / "plan.json").read_text())
run = len(list(directory.glob("run-*.jsonl")))
mode = plan[min(run, len(plan) - 1)]
log = open(directory / f"run-{run}.jsonl", "w")

def note(**fields):
    log.write(json.dumps({"time": time.time(), **fields}) + "\n")
    log.flush()

def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

note(event="start", mode=mode)
print(f"INFO stub run {run}: {mode}", file=sys.stderr, flush=True)
if mode == "partial":
    sys.stdout.write('{"type": "rea')
    sys.stdout.flush()
    note(event="exit")
    sys.exit(4)
if mode == "never_ready":
    time.sleep(3600)
send({"type": "ready"})
if mode == "crash":
    note(event="exit")
    sys.exit(3)
if mode == "hang":
    time.sleep(3600)
samples = set()
for line in sys.stdin:
    message = json.loads(line)
    note(event="message", message=message)
    if message["type"] == "heartbeat_request" and mode != "silent":
        seq = message["seq"]
        if mode == "busy":
            # Processing, with a backlog that keeps growing.
            progress = {"processed": seq * 10, "queue_depth": seq * 100}
        elif mode == "stuck_worker":
            progress = {"processed": 5, "queue_depth": 10}
        else:
            # The worker is a second behind the stream.
            progress = {"processed": seq, "last_event_ns": time.time_ns() - 10**9}
        send({"type": "heartbeat", "seq": seq, **progress})
    elif message["type"] == "register" and mode == "crash_on_register":
        note(event="exit")
        sys.exit(5)
    elif message["type"] == "sample_start":
        samples.add(message["sample_uuid"])
    elif message["type"] == "sample_end":
        if mode == "crash_on_sample_end":
            note(event="exit")
            sys.exit(6)
        samples.discard(message["sample_uuid"])
        send({"type": "sample_finalized", "sample_uuid": message["sample_uuid"]})
    elif message["type"] == "shutdown":
        if mode == "ignore_shutdown":
            time.sleep(3600)
        break
for uuid in sorted(samples):
    send({"type": "sample_finalized", "sample_uuid": uuid})
send({"type": "stats", "counts": {"run": run}})
"""

DELAYS = (0.05, 0.1, 0.2, 0.4)

CONTEXT = ExecContext(
    sample_uuid="s1",
    eval_id="e",
    run_id="r",
    epoch=1,
    span_id="tool",
    agent_span_id=None,
)


class Gap(NamedTuple):
    sample_uuid: str
    start_ns: int
    end_ns: int
    reason: str


class GapRecorder:
    def __init__(self) -> None:
        self.gaps: list[Gap] = []
        self.closed = False

    def gap(self, sample_uuid: str, start_ns: int, end_ns: int, reason: str) -> None:
        self.gaps.append(Gap(sample_uuid, start_ns, end_ns, reason))

    def close(self) -> None:
        self.closed = True


class Stub(NamedTuple):
    directory: Path
    supervisor: CorrelatorSupervisor
    gaps: GapRecorder

    def runs(self) -> list[list[dict[str, Any]]]:
        return [
            [json.loads(line) for line in path.read_text().splitlines()]
            for path in sorted(
                self.directory.glob("run-*.jsonl"), key=lambda p: int(p.stem[4:])
            )
        ]

    def messages(self, run: int) -> list[dict[str, Any]]:
        runs = self.runs()
        if run >= len(runs):
            return []
        return [
            n["message"]
            for n in runs[run]
            if n["event"] == "message" and n["message"]["type"] != "heartbeat_request"
        ]


@contextlib.contextmanager
def stub(tmp_path: Path, plan: list[str], **kwargs: Any) -> Iterator[Stub]:
    (tmp_path / "stub.py").write_text(STUB)
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    gaps = GapRecorder()
    options: dict[str, Any] = dict(
        restart_delays=DELAYS,
        # Long enough that a loaded test machine doesn't miss 3 in a row.
        heartbeat_interval=0.5,
        shutdown_timeout=1.0,
        gap_exporter=gaps,
    )
    supervisor = CorrelatorSupervisor(
        [sys.executable, str(tmp_path / "stub.py"), str(tmp_path)],
        **(options | kwargs),
    )
    supervisor.start()
    try:
        yield Stub(tmp_path, supervisor, gaps)
    finally:
        supervisor.stop()


def wait_for(condition: Callable[[], bool], timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def registration(marker: str, sample_uuid: str = "s1") -> ExecRegistration:
    return ExecRegistration(
        marker=marker,
        time=datetime.now(timezone.utc),
        sample_uuid=sample_uuid,
        eval_id="e",
        run_id="r",
        epoch=1,
        span_id=f"tool-{marker}",
        agent_span_id=None,
        sandbox="docker",
        project="p",
        service="default",
        exec_path="api",
    )


def started(marker: str, container_id: str = "c" * 64) -> ExecStarted:
    return ExecStarted(
        marker=marker,
        time=datetime.now(timezone.utc),
        pid=100,
        exec_id="x",
        container_id=container_id,
    )


def finished(marker: str) -> ExecFinished:
    return ExecFinished(
        marker=marker,
        time=datetime.now(timezone.utc),
        exit_code=0,
        pid=100,
        exec_id="x",
        container_id=None,
        error=None,
    )


def test_messages_reach_the_child_and_it_stops_cleanly(tmp_path: Path) -> None:
    with stub(tmp_path, ["ok"]) as s:
        assert s.supervisor.wait_ready(10)
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        s.supervisor.send(registration("m"))
        s.supervisor.send(finished("m"))
        wait_for(lambda: len(s.messages(0)) == 3)
        assert s.supervisor.child_pid is not None
    assert [m["type"] for m in s.messages(0)] == [
        "sample_start",
        "register",
        "exec_finished",
        "shutdown",
    ]
    assert s.supervisor.last_stats == {"run": 0}
    assert s.supervisor.restarts == 0
    assert s.gaps.gaps == []
    assert s.gaps.closed
    assert s.supervisor.sample_complete("s1")


def test_a_restarted_child_gets_running_samples_containers_and_inflight_execs(
    tmp_path: Path,
) -> None:
    # A long first delay, so the messages below arrive while no child runs.
    with stub(tmp_path, ["crash_on_register", "ok"], restart_delays=(1.0,)) as s:
        supervisor = s.supervisor
        assert supervisor.wait_ready(10)
        supervisor.send(SampleStarted(sample_uuid="s1"))
        supervisor.send(SampleStarted(sample_uuid="s2"))
        supervisor.send(SampleEnded(sample_uuid="s2"))
        supervisor.send(registration("done"))
        wait_for(lambda: supervisor.child_pid is None)
        # Tracked, and re-sent to the next child if still in flight.
        supervisor.send(started("done", "d" * 64))
        supervisor.send(finished("done"))
        supervisor.send(registration("m"))
        supervisor.send(started("m"))
        wait_for(lambda: len(s.messages(1)) >= 4 and supervisor.readies == 2)
        assert not supervisor.sample_complete("s1")
        supervisor.send(SampleStarted(sample_uuid="s3"))
        wait_for(lambda: len(s.messages(1)) >= 5)
    resent = s.messages(1)
    assert [m["type"] for m in resent] == [
        "sample_start",
        "container",
        "container",
        "register",
        "exec_started",
        "sample_start",
        "shutdown",
    ]
    assert resent[0]["sample_uuid"] == "s1"
    assert {(m["container_id"], m["sample_uuid"]) for m in resent[1:3]} == {
        ("d" * 64, "s1"),
        ("c" * 64, "s1"),
    }
    assert resent[3]["marker"] == resent[4]["marker"] == "m"
    assert supervisor.restarts == 1
    assert supervisor.stuck_kills == 0
    (gap,) = s.gaps.gaps
    assert gap.sample_uuid == "s1" and gap.reason == "correlator_exited"
    runs = s.runs()
    crashed = runs[0][-1]["time"] * 1e9
    restarted = runs[1][0]["time"] * 1e9
    assert gap.start_ns <= crashed <= restarted <= gap.end_ns
    assert not supervisor.sample_complete("s1")
    assert supervisor.sample_complete("s3")


def test_restarts_back_off_and_stop_at_the_limit(tmp_path: Path) -> None:
    with stub(tmp_path, ["crash"]) as s:
        supervisor = s.supervisor
        supervisor.send(SampleStarted(sample_uuid="s1"))
        wait_for(lambda: supervisor.failed)
        supervisor.send(registration("m"))
        supervisor.send(SampleStarted(sample_uuid="s2"))
        assert not supervisor.sample_complete("s2")
    runs = s.runs()
    assert len(runs) == 6
    assert supervisor.restarts == 5
    waits = [
        later[0]["time"] - earlier[-1]["time"] for earlier, later in zip(runs, runs[1:])
    ]
    for wait, delay in zip(waits, [*DELAYS, DELAYS[-1]], strict=True):
        assert wait >= delay
    assert waits[3] > waits[0]
    # One gap per restart, then the one that never closed, recorded when the
    # supervisor stops.
    assert [(g.sample_uuid, g.reason) for g in s.gaps.gaps] == [
        *[("s1", "correlator_exited")] * 5,
        ("s1", "correlator_restart_limit"),
        ("s2", "correlator_restart_limit"),
    ]


@pytest.mark.parametrize("mode", ["silent", "hang"])
def test_a_stuck_child_is_killed_after_missed_heartbeats_and_restarted(
    tmp_path: Path, mode: str
) -> None:
    with stub(tmp_path, [mode, "ok"], heartbeat_interval=0.1) as s:
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        wait_for(
            lambda: len(s.runs()) == 2 and s.supervisor.sample_complete("s1") is False
        )
        wait_for(lambda: s.supervisor.stuck_kills == 1 and len(s.gaps.gaps) == 1)
        first_heartbeats = [n for n in s.runs()[0] if n["event"] == "message"]
        # The restarted child answers, so it isn't killed.
        time.sleep(0.6)
        assert s.supervisor.stuck_kills == 1
        assert len(s.runs()) == 2
    assert s.supervisor.restarts == 1
    if mode == "silent":
        requests = [n["message"]["type"] for n in first_heartbeats]
        assert requests[:4] == ["sample_start", *["heartbeat_request"] * 3]
    (gap,) = s.gaps.gaps
    started_ns = s.runs()[0][0]["time"] * 1e9
    assert gap.start_ns >= started_ns - 1e9
    assert gap.end_ns - gap.start_ns >= 0.3e9


def child_threads() -> set[str]:
    return {
        t.name
        for t in threading.enumerate()
        if t.name.startswith("correlator-") and t.name != "correlator-supervisor"
    }


def open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_exited_children_leave_no_threads_or_pipes(tmp_path: Path) -> None:
    fds = open_fds()
    with stub(tmp_path, ["crash", "crash", "crash", "ok"]) as s:
        wait_for(lambda: s.supervisor.restarts == 3 and s.supervisor.readies == 4)
        wait_for(lambda: child_threads() == {"correlator-4"})
        # The running child's stdin, stdout and stderr.
        assert open_fds() == fds + 3
    wait_for(lambda: child_threads() == set())
    assert open_fds() == fds


def test_a_busy_child_with_a_growing_queue_is_kept(tmp_path: Path) -> None:
    with stub(tmp_path, ["busy"], heartbeat_interval=0.1, stall_timeout=0.3) as s:
        wait_for(lambda: s.supervisor.queue_depth >= 1000)
    assert s.supervisor.stuck_kills == 0
    assert s.supervisor.restarts == 0


def test_a_stuck_worker_with_a_responsive_reader_is_killed(tmp_path: Path) -> None:
    with stub(
        tmp_path, ["stuck_worker", "ok"], heartbeat_interval=0.1, stall_timeout=0.3
    ) as s:
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        wait_for(lambda: s.supervisor.stuck_kills == 1 and len(s.gaps.gaps) == 1)
        killed = s.runs()[0]
        answered = [n for n in killed if n["event"] == "message"]
        # Its reader answered every request, so it wasn't killed for missed heartbeats.
        assert len(answered) >= 4
        time.sleep(0.6)
        assert s.supervisor.stuck_kills == 1
    assert s.supervisor.restarts == 1


def test_the_gap_starts_at_the_last_event_the_child_processed(tmp_path: Path) -> None:
    with stub(tmp_path, ["ok", "ok"]) as s:
        sample_start = time.time_ns()
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        time.sleep(1.5)
        pid = s.supervisor.child_pid
        assert pid is not None
        killed = time.time_ns()
        os.kill(pid, signal.SIGKILL)
        wait_for(lambda: len(s.gaps.gaps) == 1)
    (gap,) = s.gaps.gaps
    assert sample_start < gap.start_ns < killed - 0.8e9


# Port 9 (discard) is closed, so each export is refused and retried.
UNREACHABLE_COLLECTOR = "http://127.0.0.1:9"


def test_an_unreachable_collector_doesnt_hold_up_restarts_or_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", UNREACHABLE_COLLECTOR)
    with stub(
        tmp_path, ["crash_on_register", "ok"], gap_exporter=OTelGapExporter()
    ) as s:
        assert s.supervisor.wait_ready(10)
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        crashed = time.monotonic()
        s.supervisor.send(registration("m"))
        # The gap is exported when the new child is ready.
        wait_for(lambda: s.supervisor.readies == 2)
        assert time.monotonic() - crashed < 2
        stopping = time.monotonic()
    assert time.monotonic() - stopping < CLOSE_TIMEOUT + 2


def test_a_child_that_exits_before_finalizing_an_ended_sample_leaves_a_gap(
    tmp_path: Path,
) -> None:
    with stub(tmp_path, ["crash_on_sample_end", "ok"]) as s:
        supervisor = s.supervisor
        assert supervisor.wait_ready(10)
        supervisor.send(SampleStarted(sample_uuid="s1"))
        wait_for(lambda: len(s.messages(0)) == 1)
        assert supervisor.sample_complete("s1")
        ending = time.time_ns()
        supervisor.send(SampleEnded(sample_uuid="s1"))
        wait_for(lambda: len(s.gaps.gaps) == 1)
        assert not supervisor.sample_complete("s1")
    (gap,) = s.gaps.gaps
    assert gap.sample_uuid == "s1" and gap.reason == "correlator_exited"
    assert gap.start_ns <= ending <= gap.end_ns


def test_a_finalized_sample_has_no_gap_when_the_child_exits_later(
    tmp_path: Path,
) -> None:
    with stub(tmp_path, ["crash_on_register", "ok"]) as s:
        supervisor = s.supervisor
        assert supervisor.wait_ready(10)
        supervisor.send(SampleStarted(sample_uuid="s1"))
        supervisor.send(SampleEnded(sample_uuid="s1"))
        wait_for(lambda: len(s.messages(0)) == 2)
        supervisor.send(registration("m", sample_uuid="s2"))
        wait_for(lambda: supervisor.readies == 2)
    assert s.gaps.gaps == []
    assert supervisor.sample_complete("s1")


def test_samples_are_finalized_at_shutdown_or_get_a_gap(tmp_path: Path) -> None:
    with stub(tmp_path, ["ok"]) as s:
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        wait_for(lambda: len(s.messages(0)) == 1)
    assert s.gaps.gaps == []
    (tmp_path / "ignores").mkdir()
    with stub(tmp_path / "ignores", ["ignore_shutdown"], shutdown_timeout=0.5) as s:
        s.supervisor.send(SampleStarted(sample_uuid="s1"))
        s.supervisor.send(SampleEnded(sample_uuid="s1"))
        s.supervisor.send(SampleStarted(sample_uuid="s2"))
        wait_for(lambda: len(s.messages(0)) == 3)
    assert sorted(g.sample_uuid for g in s.gaps.gaps) == ["s2"]


def test_a_partial_line_from_a_child_is_discarded(tmp_path: Path) -> None:
    with stub(tmp_path, ["partial", "ok"]) as s:
        assert s.supervisor.wait_ready(10)
        assert len(s.runs()) == 2
    assert s.supervisor.restarts == 1


def test_a_child_that_ignores_shutdown_is_killed(tmp_path: Path) -> None:
    with stub(tmp_path, ["ignore_shutdown"], shutdown_timeout=0.5) as s:
        assert s.supervisor.wait_ready(10)
        pid = s.supervisor.child_pid
        begun = time.monotonic()
    assert time.monotonic() - begun < 5
    assert pid is not None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def stub_supervisor(tmp_path: Path, plan: list[str]) -> CorrelatorSupervisor:
    (tmp_path / "stub.py").write_text(STUB)
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    return CorrelatorSupervisor(
        [sys.executable, str(tmp_path / "stub.py"), str(tmp_path)],
        restart_delays=DELAYS,
        shutdown_timeout=0.5,
    )


async def test_a_running_correlator_gets_registrations_until_it_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(EXEC_REGISTRATIONS_ENV, raising=False)
    supervisor = stub_supervisor(tmp_path, ["ok"])
    await correlator_hooks.run_correlator(supervisor)
    try:
        assert correlator_hooks.current_supervisor() is supervisor
        register_exec("m", CONTEXT, sandbox="docker")
        exec_finished("m", exit_code=0)
        assert correlator_hooks.telemetry_complete("s1") is True
    finally:
        await correlator_hooks.stop_correlator()
    register_exec("after", CONTEXT, sandbox="docker")
    assert correlator_hooks.telemetry_complete("s1") is None
    runs = Stub(tmp_path, supervisor, GapRecorder()).messages(0)
    assert [(m["type"], m.get("marker")) for m in runs] == [
        ("register", "m"),
        ("exec_finished", "m"),
        ("shutdown", None),
    ]


async def test_a_correlator_that_is_never_ready_stops_the_run(tmp_path: Path) -> None:
    supervisor = stub_supervisor(tmp_path, ["never_ready"])
    with pytest.raises(PrerequisiteError, match="didn't start reading"):
        await correlator_hooks.run_correlator(supervisor, ready_timeout=0.3)
    assert correlator_hooks.current_supervisor() is None
    assert supervisor.child_pid is None


async def test_cancelling_the_start_stops_the_child(tmp_path: Path) -> None:
    supervisor = stub_supervisor(tmp_path, ["never_ready"])
    with anyio.move_on_after(0.3) as scope:
        await correlator_hooks.run_correlator(supervisor)
    assert scope.cancelled_caught
    assert correlator_hooks.current_supervisor() is None
    # The supervisor thread has ended, and the child with it.
    assert supervisor.child_pid is None
    assert not any(t.name == "correlator-supervisor" for t in threading.enumerate())


def test_telemetry_completeness_is_set_on_the_root_span() -> None:
    spans = InMemorySpanExporter()
    exporter = SampleTraceExporter(
        SimpleSpanProcessor(spans),
        SimpleLogRecordProcessor(InMemoryLogRecordExporter()),
    )
    for uuid, complete in [("a", True), ("b", False), ("c", None)]:
        exporter.sample_started(
            SampleIds(
                sample_uuid=uuid,
                eval_id="e",
                run_id="r",
                eval_set_id=None,
                sample_id=1,
                epoch=1,
                task_name="t",
            ),
            1,
        )
        exporter.sample_ended(uuid, None, 2, telemetry_complete=complete)
    values = {
        s.attributes["inspect.sample.uuid"]: s.attributes.get(
            "inspect.telemetry.complete"
        )
        for s in spans.get_finished_spans()
        if s.attributes is not None
    }
    assert values == {"a": True, "b": False, "c": None}


def test_a_gap_span_marks_the_sample_incomplete() -> None:
    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    exporter = OTelGapExporter(
        Providers(
            Processors(SimpleSpanProcessor(spans), SimpleLogRecordProcessor(logs)),
            HARNESS_EMITTER,
        )
    )
    exporter.gap("s1", 1_000, 3_000, "correlator_exited")
    exporter.close()
    (span,) = spans.get_finished_spans()
    assert span.name == "telemetry_gap"
    assert span.parent is not None
    assert span.parent.span_id == int(otel_sample_span_id("s1"), 16)
    assert (span.start_time, span.end_time) == (1_000, 3_000)
    assert span.attributes is not None
    assert span.attributes["inspect.telemetry.complete"] is False
    (record,) = logs.get_finished_logs()
    assert record.log_record.attributes is not None
    assert record.log_record.attributes["inspect.telemetry.complete"] is False


SWITCHES = [
    AGENT_TELEMETRY_ENV,
    CORRELATOR_ENV,
    EXEC_REGISTRATIONS_ENV,
    "INSPECT_OTEL_ENABLED",
    "INSPECT_DOCKER_EXEC",
]

UNSET_EVAL = """
import sys, threading
from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
(log,) = eval(Task(dataset=[Sample(input="hi")]), model="mockllm/model",
              display="none", log_dir=sys.argv[1])
assert log.status == "success", log.status
print(sorted(m for m in sys.modules if m.startswith("inspect_ai._telemetry.correlator")))
print(sorted(t.name for t in threading.enumerate() if t.name.startswith("correlator")))
"""


def test_without_the_switches_an_eval_starts_no_correlator(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in SWITCHES}
    result = subprocess.run(
        [sys.executable, "-c", UNSET_EVAL, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    modules, threads = result.stdout.strip().splitlines()[-2:]
    assert (modules, threads) == ("[]", "[]")
