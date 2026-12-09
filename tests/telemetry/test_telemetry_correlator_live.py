"""The live correlator: its protocol with Inspect and its incremental attribution."""

import io
import json
import os
import random
import statistics
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Callable, NamedTuple

import pytest
from opentelemetry.sdk._logs import ReadableLogRecord
from opentelemetry.sdk._logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode
from pydantic import BaseModel
from test_telemetry_correlator import FIXTURES, SCENARIOS, load

from inspect_ai._telemetry._ids import (
    otel_process_span_id,
    otel_sample_span_id,
    otel_span_id,
    otel_trace_id,
)
from inspect_ai._telemetry._registrations import (
    ExecFinished,
    ExecRegistration,
    ExecStarted,
)
from inspect_ai._telemetry.correlator._attribute import ProcessAttribution, correlate
from inspect_ai._telemetry.correlator._child import run_child
from inspect_ai._telemetry.correlator._export import CLOSE_TIMEOUT, OTelSink
from inspect_ai._telemetry.correlator._incremental import IncrementalAttribution
from inspect_ai._telemetry.correlator._live import (
    EventOutput,
    LiveCorrelator,
    ProcessSpan,
    RootMissingOutput,
)
from inspect_ai._telemetry.correlator._protocol import (
    ContainerKnown,
    Heartbeat,
    HeartbeatRequest,
    Ready,
    SampleEnded,
    SampleFinalized,
    SampleStarted,
    Shutdown,
    Stats,
    decode_child_message,
    decode_parent_message,
    encode,
)
from inspect_ai._telemetry.correlator._registry import (
    Container,
    Registry,
    build_registry,
    exec_info,
)
from inspect_ai._telemetry.correlator._tetragon import Event, parse_events, parse_time
from inspect_ai._telemetry.otel._setup import (
    CORRELATOR_EMITTER,
    Processors,
    Providers,
)

TIME = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)


def registration(
    marker: str, sample_uuid: str = "s1", span_id: str = "tool"
) -> ExecRegistration:
    return ExecRegistration(
        marker=marker,
        time=TIME,
        sample_uuid=sample_uuid,
        eval_id="e",
        run_id="r",
        epoch=1,
        span_id=span_id,
        agent_span_id="agent",
        sandbox="docker",
        project="p",
        service="default",
        exec_path="api",
    )


@pytest.mark.parametrize(
    "message",
    [
        registration("m"),
        ExecStarted(marker="m", time=TIME, pid=7, exec_id="x", container_id="c" * 64),
        ContainerKnown(container_id="c" * 64, sample_uuid="s1"),
        SampleStarted(sample_uuid="s1"),
        SampleEnded(sample_uuid="s1"),
        HeartbeatRequest(seq=3),
        Shutdown(),
    ],
)
def test_parent_messages_round_trip(message: BaseModel) -> None:
    line = encode(message)
    assert line.endswith("\n") and line.count("\n") == 1
    assert decode_parent_message(line) == message


def test_invalid_parent_messages_raise() -> None:
    with pytest.raises(ValueError, match="Invalid message"):
        decode_parent_message('{"type": "nope"}')


def test_child_messages_round_trip_and_partial_lines_are_discarded() -> None:
    for message in [
        Ready(),
        Heartbeat(seq=2, processed=3, last_event_ns=4, queue_depth=5),
        SampleFinalized(sample_uuid="s1"),
        Stats(counts={"events": 4}),
    ]:
        assert decode_child_message(encode(message)) == message
    line = encode(Stats(counts={"events": 4}))
    assert decode_child_message(line[: len(line) // 2]) is None
    assert decode_child_message("not json") is None
    assert decode_child_message('{"type": "register"}') is None


# The live correlator, with a fake clock.

CONTAINER = "c" * 64
SAMPLE = "s1"
WALL_NS = 1_800_000_000_000_000_000


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class ListSink:
    def __init__(self) -> None:
        self.events: list[EventOutput] = []
        self.spans: list[ProcessSpan] = []
        self.missing: list[RootMissingOutput] = []

    def event(self, output: EventOutput) -> None:
        self.events.append(output)

    def process_span(self, span: ProcessSpan) -> None:
        self.spans.append(span)

    def root_missing(self, output: RootMissingOutput) -> None:
        self.missing.append(output)

    def close(self) -> None:
        pass

    def attributions(self) -> list[tuple[int | None, str]]:
        return [(o.event.process.pid, o.attribution.attribution) for o in self.events]


class Live(NamedTuple):
    correlator: LiveCorrelator
    sink: ListSink
    clock: FakeClock


@pytest.fixture
def live() -> Live:
    sink, clock = ListSink(), FakeClock()
    return Live(
        LiveCorrelator(sink, clock=clock, wall_clock_ns=lambda: WALL_NS), sink, clock
    )


def started(marker: str, pid: int) -> ExecStarted:
    return ExecStarted(
        marker=marker, time=TIME, pid=pid, exec_id="x", container_id=CONTAINER
    )


def finished(marker: str, pid: int | None) -> ExecFinished:
    return ExecFinished(
        marker=marker,
        time=TIME,
        exit_code=0,
        pid=pid,
        exec_id=None,
        container_id=None,
        error=None,
    )


def tetragon(
    kind: str,
    pid: int,
    *,
    parent: int,
    marker: str | None = None,
    binary: str = "/bin/sh",
    parent_binary: str = "/bin/sh",
    parent_outside: bool = False,
    start: int = 1,
    time: int = 1,
) -> Event:
    """A Tetragon event; a process's exec ID is `e<pid>`."""

    def timestamp(second: int) -> str:
        return f"2026-12-09T12:00:{second:02d}Z"

    process: dict[str, object] = {
        "exec_id": f"e{pid}",
        "parent_exec_id": f"e{parent}",
        "pid": pid,
        "binary": binary,
        "docker": CONTAINER[:31],
        "start_time": timestamp(start),
    }
    if marker is not None:
        process["environment_variables"] = [{"Key": "INSPECT_EXEC_ID", "Value": marker}]
    parent_process: dict[str, object] = {
        "exec_id": f"e{parent}",
        "pid": parent,
        "binary": "/usr/bin/runc" if parent_outside else parent_binary,
    }
    if not parent_outside:
        parent_process["docker"] = CONTAINER[:31]
    (event,) = parse_events(
        [
            json.dumps(
                {
                    kind: {"process": process, "parent": parent_process},
                    "time": timestamp(time),
                }
            )
        ]
    ).events
    return event


def root(pid: int = 100, marker: str = "m") -> Event:
    return tetragon(
        "process_exec",
        pid,
        parent=50,
        marker=marker,
        binary="/usr/bin/timeout",
        parent_outside=True,
    )


def child(pid: int = 101, parent: int = 100, marker: str | None = "m") -> Event:
    return tetragon(
        "process_exec", pid, parent=parent, marker=marker, binary="/bin/bash"
    )


def registered(live: Live, marker: str = "m", pid: int = 100) -> None:
    live.correlator.register(registration(marker))
    live.correlator.exec_started(started(marker, pid))


def test_a_root_and_its_child_are_emitted_without_waiting(live: Live) -> None:
    registered(live)
    live.correlator.event(root())
    live.correlator.event(child())
    live.correlator.tick()
    assert live.sink.attributions() == [(100, "root"), (101, "descendant")]
    record = live.sink.events[1].record
    assert record["inspect.sample.uuid"] == SAMPLE
    assert record["inspect.span.id"] == "tool"
    assert record["inspect.exec.marker"] == "m"
    assert "inspect.correction" not in record


def test_a_child_that_arrives_before_its_root_waits_for_it(live: Live) -> None:
    registered(live)
    live.correlator.event(child())
    live.correlator.tick()
    assert live.sink.events == []
    assert live.correlator.held_events == 1
    live.correlator.event(root())
    live.correlator.tick()
    assert live.sink.attributions() == [(101, "descendant"), (100, "root")]
    assert all(o.corrects is None for o in live.sink.events)


def test_events_before_the_exec_starts_wait_for_its_container(live: Live) -> None:
    live.correlator.register(registration("m"))
    live.correlator.event(root())
    live.correlator.tick()
    assert live.sink.events == [] and live.correlator.held_events == 1
    live.correlator.exec_started(started("m", 100))
    live.correlator.tick()
    assert live.sink.attributions() == [(100, "root")]


def test_unlinked_events_are_emitted_after_the_hold(live: Live) -> None:
    registered(live)
    orphan = tetragon("process_exec", 120, parent=1, marker="m", binary="/bin/touch")
    live.correlator.event(orphan)
    live.clock.now += 4.9
    live.correlator.tick()
    assert live.sink.events == []
    live.clock.now += 0.2
    live.correlator.tick()
    assert live.sink.attributions() == [(120, "sample_only")]
    assert live.sink.events[0].record["inspect.process.marker"] == "m"


def test_a_late_link_corrects_an_emitted_record(live: Live) -> None:
    registered(live)
    live.correlator.event(child())
    live.clock.now += 5
    live.correlator.tick()
    assert live.sink.attributions() == [(101, "sample_only")]
    live.correlator.event(root())
    live.correlator.tick()
    assert live.sink.attributions() == [
        (101, "sample_only"),
        (101, "descendant"),
        (100, "root"),
    ]
    correction = live.sink.events[1]
    assert correction.corrects is not None
    assert correction.corrects.attribution == "sample_only"
    assert correction.record["inspect.correction"] is True
    assert correction.record["inspect.previous_attribution"] == "sample_only"
    assert live.correlator.counts["corrections"] == 1


def test_a_root_is_missing_once_its_exec_has_finished_and_the_grace_has_passed(
    live: Live,
) -> None:
    registered(live)
    live.clock.now += 60
    live.correlator.tick()
    assert live.sink.missing == []
    live.correlator.exec_finished(finished("m", 100))
    live.clock.now += 2.9
    live.correlator.tick()
    assert live.sink.missing == []
    live.clock.now += 0.2
    live.correlator.tick()
    (missing,) = live.sink.missing
    assert missing.record["type"] == "inspect_root_missing"
    assert missing.record["inspect.root_missing.reason"] == "no_root_event"
    assert missing.record["inspect.span.id"] == "tool"
    assert missing.record["inspect.exec.pid"] == 100
    live.correlator.close()
    assert len(live.sink.missing) == 1


def test_a_root_still_queued_behind_a_backlog_is_not_missing(live: Live) -> None:
    registered(live)
    live.correlator.exec_finished(finished("m", 100))
    live.clock.now += 3.1
    live.correlator.tick(caught_up=False)
    assert live.sink.missing == []
    live.correlator.event(root())
    live.correlator.tick(caught_up=False)
    live.correlator.close()
    assert live.sink.missing == []
    assert live.sink.attributions() == [(100, "root")]


def test_a_root_is_missing_once_the_stream_has_passed_the_grace(live: Live) -> None:
    registered(live)
    live.correlator.exec_finished(finished("m", 100))
    # The exec finished at 12:00:00, by Inspect's clock.
    live.correlator.event(tetragon("process_exec", 300, parent=1, time=2))
    live.correlator.tick(caught_up=False)
    assert live.sink.missing == []
    live.correlator.event(tetragon("process_exec", 301, parent=1, time=3))
    live.correlator.tick(caught_up=False)
    (missing,) = live.sink.missing
    assert missing.missing.exec.marker == "m"


def test_a_late_root_withdraws_its_missing_record(live: Live) -> None:
    registered(live)
    live.correlator.exec_finished(finished("m", 100))
    live.clock.now += 3.1
    live.correlator.tick()
    live.correlator.event(root())
    live.correlator.tick()
    reported, withdrawn = live.sink.missing
    assert not reported.withdrawn and withdrawn.withdrawn
    assert withdrawn.record["inspect.correction"] is True
    assert withdrawn.record["inspect.root_missing.withdrawn"] is True
    assert withdrawn.record["inspect.exec.marker"] == "m"
    assert live.correlator.counts["roots_missing_withdrawn"] == 1
    live.correlator.close()
    assert len(live.sink.missing) == 2


def test_an_exec_whose_process_never_started_is_not_missing_a_root(live: Live) -> None:
    live.correlator.register(registration("m"))
    live.correlator.exec_finished(finished("m", None))
    live.clock.now += 10
    live.correlator.tick()
    live.correlator.close()
    assert live.sink.missing == []


def test_process_spans_end_at_exit_execve_or_the_end_of_the_sample(
    live: Live,
) -> None:
    registered(live)
    live.correlator.event(root())
    bash = tetragon(
        "process_exec", 101, parent=100, marker="m", binary="/bin/bash", start=2
    )
    curl = tetragon(
        "process_exec", 101, parent=101, marker="m", binary="/usr/bin/curl", start=3
    )
    # `curl` replaced `bash` in the same PID, so it links to bash's exec ID.
    curl = curl._replace(process=curl.process._replace(exec_id="e101-curl"))
    live.correlator.event(bash)
    live.correlator.event(curl)
    exit_event = tetragon(
        "process_exit", 100, parent=50, marker="m", parent_outside=True, time=9
    )
    live.correlator.event(exit_event)
    live.correlator.tick()
    spans = {s.process.binary: s for s in live.sink.spans}
    assert spans["/usr/bin/timeout"].ended_by == "exit"
    assert spans["/usr/bin/timeout"].end == parse_time("2026-12-09T12:00:09Z")
    assert spans["/bin/bash"].ended_by == "execve"
    assert spans["/bin/bash"].end == parse_time("2026-12-09T12:00:03Z")
    assert "/usr/bin/curl" not in spans
    live.correlator.close()
    curl_span = next(s for s in live.sink.spans if s.process.binary == "/usr/bin/curl")
    assert (curl_span.ended_by, curl_span.end) == ("sample_end", WALL_NS)
    assert curl_span.attribution.attribution == "descendant"


def test_sample_state_is_discarded_after_the_sample_ends(live: Live) -> None:
    registered(live)
    live.correlator.event(root())
    live.correlator.sample_ended(SAMPLE)
    live.clock.now += 9.9
    live.correlator.tick()
    assert live.correlator.counts["samples_discarded"] == 0
    live.clock.now += 0.2
    live.correlator.tick()
    assert live.correlator.counts["samples_discarded"] == 1
    # The container is forgotten with its sample.
    live.correlator.event(child(pid=102))
    live.clock.now += 5
    live.correlator.tick()
    assert live.sink.attributions() == [(100, "root")]
    assert live.correlator.counts["unknown_container_events"] == 1


def test_samples_that_never_end_are_discarded_after_the_time_limit() -> None:
    sink, clock = ListSink(), FakeClock()
    correlator = LiveCorrelator(sink, clock=clock, max_sample_age=60)
    correlator.register(registration("m"))
    clock.now += 61
    correlator.tick()
    assert correlator.counts["samples_expired"] == 1
    assert correlator.counts["samples_discarded"] == 1


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("order", ["registrations_first", "events_first", "reversed"])
def test_live_attribution_of_fixtures_matches_offline(
    scenario: str, order: str
) -> None:
    fixture = load(scenario)
    sink, clock = ListSink(), FakeClock()
    correlator = LiveCorrelator(sink, clock=clock)
    events = list(reversed(fixture.events)) if order == "reversed" else fixture.events

    def send_records() -> None:
        for record in fixture.records:
            if isinstance(record, ExecRegistration):
                correlator.register(record)
            elif isinstance(record, ExecStarted):
                correlator.exec_started(record)
            else:
                correlator.exec_finished(record)
            correlator.tick()

    if order != "events_first":
        send_records()
    for event in events:
        correlator.event(event)
        correlator.tick()
    if order == "events_first":
        send_records()
    clock.now += 1
    correlator.close()

    final = {id(o.event): o.attribution for o in sink.events}
    offline = correlate(fixture.events, build_registry(fixture.records))
    for event, expected in zip(offline.events, offline.attributions, strict=True):
        if id(event) in final:
            assert final[id(event)] == expected, event.process.binary
        else:
            # Host processes, and events in unknown containers, are dropped.
            assert expected.attribution == "unattributed"
    expected_missing = [m.exec.marker for m in offline.roots.missing]
    # With events in reverse, stream time passes the grace before a root event
    # arrives, so a root can be reported missing and then withdrawn.
    withdrawn = [m.missing.exec.marker for m in sink.missing if m.withdrawn]
    reported = [m.missing.exec.marker for m in sink.missing if not m.withdrawn]
    for marker in withdrawn:
        reported.remove(marker)
    assert reported == expected_missing
    if order != "reversed":
        assert withdrawn == []


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("seed", range(8))
def test_incremental_attribution_matches_correlate_after_each_update(
    scenario: str, seed: int
) -> None:
    fixture = load(scenario)
    rng = random.Random(seed)
    events = list(fixture.events)
    rng.shuffle(events)
    records = list(fixture.records)
    incremental = IncrementalAttribution()
    registered: dict[str, ExecRegistration] = {}
    starts: dict[str, ExecStarted] = {}
    finishes: dict[str, ExecFinished] = {}
    containers: dict[str, Container] = {}
    while events or records:
        if records and (not events or rng.random() < 0.1):
            record = records.pop(0)
            if isinstance(record, ExecRegistration):
                registered[record.marker] = record
            elif record.marker not in registered:
                continue
            elif isinstance(record, ExecStarted):
                starts[record.marker] = record
            else:
                finishes[record.marker] = record
            registration = registered[record.marker]
            info = exec_info(
                registration, starts.get(record.marker), finishes.get(record.marker)
            )
            incremental.set_exec(info)
            if info.container_id is not None:
                containers[info.container_id] = Container(
                    info.container_id, registration.sample_uuid
                )
                incremental.add_container(info.container_id, registration.sample_uuid)
        else:
            incremental.add_event(events.pop())
        if rng.random() < 0.3 or not (events or records):
            incremental.update()
            expected = correlate(
                incremental.events, Registry(dict(incremental.execs), containers, 0)
            )
            assert [
                incremental.attribution(i) for i in range(len(incremental.events))
            ] == expected.attributions
            assert incremental.accepted == expected.roots.accepted


def test_a_late_link_or_exec_record_updates_unmarked_descendants() -> None:
    incremental = IncrementalAttribution()
    registration_m, started_m = registration("m"), started("m", 100)
    incremental.set_exec(exec_info(registration_m, started_m, None))
    incremental.add_container(CONTAINER, SAMPLE)
    containers = {CONTAINER: Container(CONTAINER, SAMPLE)}

    def check() -> list[ProcessAttribution]:
        incremental.update()
        actual = [incremental.attribution(i) for i in range(len(incremental.events))]
        registry = Registry(dict(incremental.execs), containers, 0)
        assert actual == correlate(incremental.events, registry).attributions
        return actual

    # A grandchild without the marker, before the link from its parent to the root.
    incremental.add_event(child(pid=102, parent=101, marker=None))
    incremental.add_event(root())
    assert check()[0].attribution == "sample_only"
    incremental.add_event(child(pid=101, parent=100, marker=None))
    assert check()[0].attribution == "descendant"
    incremental.set_exec(exec_info(registration_m, started_m, finished("m", 100)))
    grandchild = check()[0]
    assert grandchild.exec is not None and grandchild.exec.finished is not None


def test_tick_time_doesnt_grow_with_the_sample_history() -> None:
    sink, clock = ListSink(), FakeClock()
    correlator = LiveCorrelator(sink, clock=clock, wall_clock_ns=lambda: WALL_NS)
    registered(Live(correlator, sink, clock), pid=1000)
    correlator.event(root(pid=1000))
    ticks: list[float] = []
    # 30,000 descendants, with a tick per 50 events (250 events/s at 0.2 s ticks).
    for i in range(30_000):
        correlator.event(child(pid=2000 + i, parent=1000))
        if i % 50 == 49:
            clock.now += 0.2
            begun = time.perf_counter()
            correlator.tick()
            ticks.append(time.perf_counter() - begun)
    assert len(sink.events) == 30_001
    early, late = statistics.median(ticks[:20]), statistics.median(ticks[-20:])
    # Rerunning attribution over the whole history made the late ticks about
    # 70 times slower than the early ones.
    assert late < 3 * early + 0.001, (early, late)


# The child process's loop, with a script standing in for `tetra getevents`.


def wait_for(condition: Callable[[], bool], timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_the_child_loop_correlates_answers_heartbeats_and_shuts_down() -> None:
    fixture = FIXTURES / "scenarios/hello"
    source = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.write(open(sys.argv[1]).read()); "
        "sys.stdout.flush(); sys.stdin.read()",
        str(fixture / "tetragon.jsonl"),
    ]
    read_fd, write_fd = os.pipe()
    stdin, to_child = os.fdopen(read_fd, "r"), os.fdopen(write_fd, "w")
    stdout = io.StringIO()
    sink = ListSink()
    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(
            run_child(source, sink, stdin=stdin, stdout=stdout, tick_interval=0.05)
        )
    )
    thread.start()
    try:
        to_child.write((fixture / "registrations.jsonl").read_text())
        to_child.flush()
        wait_for(lambda: [a for _, a in sink.attributions()].count("root") == 4)
        to_child.write(encode(HeartbeatRequest(seq=7)))
        to_child.flush()
        wait_for(lambda: '"seq":7' in stdout.getvalue())
        to_child.write(encode(Shutdown()))
        to_child.flush()
        thread.join(timeout=10)
    finally:
        to_child.close()
    assert result == [0]
    messages = [decode_child_message(line) for line in stdout.getvalue().splitlines()]
    assert messages[0] == Ready()
    (heartbeat,) = [m for m in messages if isinstance(m, Heartbeat)]
    assert heartbeat.seq == 7
    assert heartbeat.processed > 0 and heartbeat.last_event_ns is not None
    # The fixture's sample, finalized at shutdown before the final stats.
    finalized = [m for m in messages if isinstance(m, SampleFinalized)]
    assert len(finalized) == 1
    assert messages.index(finalized[0]) == len(messages) - 2
    final = messages[-1]
    assert isinstance(final, Stats)
    assert final.counts["records_root"] == 4


class BlockingCorrelator(LiveCorrelator):
    """Blocks on the second event until released."""

    def __init__(self) -> None:
        super().__init__(ListSink())
        self.release = threading.Event()

    def event(self, event: Event) -> None:
        if self.counts["events"] == 1:
            self.release.wait(timeout=30)
        super().event(event)


def test_heartbeats_are_answered_while_the_worker_is_blocked() -> None:
    fixture = FIXTURES / "scenarios/hello"
    source = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.write(open(sys.argv[1]).read()); "
        "sys.stdout.flush(); sys.stdin.read()",
        str(fixture / "tetragon.jsonl"),
    ]
    read_fd, write_fd = os.pipe()
    stdin, to_child = os.fdopen(read_fd, "r"), os.fdopen(write_fd, "w")
    stdout = io.StringIO()
    correlator = BlockingCorrelator()
    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(
            run_child(
                source,
                correlator._sink,
                stdin=stdin,
                stdout=stdout,
                tick_interval=0.05,
                correlator=correlator,
            )
        )
    )
    thread.start()

    def heartbeats() -> list[Heartbeat]:
        messages = [
            decode_child_message(line) for line in stdout.getvalue().splitlines()
        ]
        return [m for m in messages if isinstance(m, Heartbeat)]

    try:
        wait_for(lambda: correlator.counts["events"] == 1)
        to_child.write(encode(HeartbeatRequest(seq=1)))
        to_child.flush()
        wait_for(lambda: len(heartbeats()) == 1)
        to_child.write(encode(HeartbeatRequest(seq=2)))
        to_child.flush()
        wait_for(lambda: len(heartbeats()) == 2)
        first, second = heartbeats()
        assert first.processed == second.processed == 1
        assert second.queue_depth > 0
        correlator.release.set()
        to_child.write(encode(Shutdown()))
        to_child.flush()
        thread.join(timeout=10)
    finally:
        correlator.release.set()
        to_child.close()
    assert result == [0]


def test_the_child_exits_with_1_when_the_event_stream_ends() -> None:
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "r") as stdin, os.fdopen(write_fd, "w"):
        code = run_child(
            [sys.executable, "-c", "pass"],
            ListSink(),
            stdin=stdin,
            stdout=io.StringIO(),
            tick_interval=0.05,
        )
    assert code == 1


# OTel export of the live correlator's output.


class Exported(NamedTuple):
    correlator: LiveCorrelator
    clock: FakeClock
    spans: InMemorySpanExporter
    logs: InMemoryLogRecordExporter

    def span(self, name: str) -> ReadableSpan:
        (span,) = [s for s in self.spans.get_finished_spans() if s.name == name]
        return span

    def records(self, event_name: str) -> list[ReadableLogRecord]:
        return [
            r
            for r in self.logs.get_finished_logs()
            if r.log_record.event_name == event_name
        ]


@pytest.fixture
def exported() -> Exported:
    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    providers = Providers(
        Processors(SimpleSpanProcessor(spans), SimpleLogRecordProcessor(logs)),
        CORRELATOR_EMITTER,
    )
    clock = FakeClock()
    correlator = LiveCorrelator(OTelSink(providers), clock=clock)
    return Exported(correlator, clock, spans, logs)


def ids(span_id: str) -> int:
    return int(span_id, 16)


def test_processes_are_spans_under_their_tool_span_or_the_sample(
    exported: Exported,
) -> None:
    correlator = exported.correlator
    correlator.register(registration("m"))
    correlator.exec_started(started("m", 100))
    correlator.event(root())
    correlator.event(child())
    orphan = tetragon("process_exec", 120, parent=1, binary="/bin/touch")
    correlator.event(orphan)
    for pid, parent in [(101, 100), (100, 50), (120, 1)]:
        correlator.event(tetragon("process_exit", pid, parent=parent, time=5))
    exported.clock.now += 5
    correlator.tick()

    timeout = exported.span("timeout")
    assert timeout.resource.attributes["service.name"] == "inspect_ai"
    assert timeout.resource.attributes["inspect.emitter"] == "correlator"
    assert timeout.context is not None and timeout.parent is not None
    assert timeout.context.trace_id == ids(otel_trace_id(SAMPLE))
    assert timeout.context.span_id == ids(otel_process_span_id(SAMPLE, "e100"))
    assert timeout.parent.span_id == ids(otel_span_id(SAMPLE, "tool"))
    assert timeout.attributes is not None
    assert timeout.attributes["inspect.attribution"] == "root"
    assert timeout.attributes["inspect.exec.marker"] == "m"
    assert timeout.attributes["inspect.agent.span_id"] == "agent"
    assert timeout.attributes["process.pid"] == 100
    assert timeout.attributes["process.executable.name"] == "timeout"
    assert timeout.attributes["inspect.process.ended_by"] == "exit"
    assert timeout.end_time == parse_time("2026-12-09T12:00:05Z")
    bash = exported.span("bash")
    assert bash.parent is not None and bash.parent.span_id == timeout.parent.span_id
    touch = exported.span("touch")
    assert touch.parent is not None
    assert touch.parent.span_id == ids(otel_sample_span_id(SAMPLE))

    (record,) = [
        r
        for r in exported.records("inspect.process_exec")
        if r.log_record.attributes is not None
        and r.log_record.attributes["process.pid"] == 100
    ]
    assert record.log_record.span_id == timeout.context.span_id
    assert record.log_record.trace_id == timeout.context.trace_id
    assert record.log_record.attributes is not None
    assert record.log_record.attributes["process.parent_pid"] == 50
    assert isinstance(record.log_record.body, str)
    assert json.loads(record.log_record.body)["inspect.attribution"] == "root"


def test_forged_markers_corrections_and_missing_roots_are_exported(
    exported: Exported,
) -> None:
    correlator = exported.correlator
    correlator.register(registration("m"))
    correlator.exec_started(started("m", 100))
    correlator.register(registration("n", span_id="tool-n"))
    correlator.exec_started(started("n", 200))
    correlator.exec_finished(finished("n", 200))
    correlator.event(child())
    exported.clock.now += 5
    correlator.tick()
    correlator.event(root())
    # A second process with marker m that looks like a root.
    forged = root(pid=130)
    correlator.event(forged)
    correlator.event(tetragon("process_exit", 130, parent=50, time=3))
    correlator.tick()

    forged_span = exported.span("timeout")
    assert forged_span.attributes is not None
    assert forged_span.attributes["inspect.attribution"] == "forged_marker"
    assert forged_span.status.status_code == StatusCode.ERROR
    (correction,) = exported.records("inspect.process.correction")
    assert correction.log_record.attributes is not None
    assert (
        correction.log_record.attributes["inspect.previous_attribution"]
        == "sample_only"
    )
    assert correction.log_record.attributes["inspect.attribution"] == "descendant"

    missing = exported.span("inspect_root_missing")
    assert missing.parent is not None
    assert missing.parent.span_id == ids(otel_span_id(SAMPLE, "tool-n"))
    assert missing.status.status_code == StatusCode.ERROR
    assert missing.attributes is not None
    assert missing.attributes["inspect.exec.marker"] == "n"
    assert missing.attributes["inspect.exec.pid"] == 200
    assert len(exported.records("inspect_root_missing")) == 1

    # The root of n arrives late: a correction, and no second span.
    correlator.event(root(pid=200, marker="n"))
    correlator.tick()
    withdrawn = [
        r
        for r in exported.records("inspect.process.correction")
        if r.log_record.attributes is not None
        and r.log_record.attributes.get("inspect.root_missing.withdrawn") is True
    ]
    assert len(withdrawn) == 1
    exported.span("inspect_root_missing")


def test_closing_the_sink_waits_only_briefly_for_an_unreachable_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Port 9 (discard) is closed, so each export is refused and retried.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    correlator = LiveCorrelator(OTelSink())
    correlator.register(registration("m"))
    correlator.exec_started(started("m", 100))
    correlator.event(root())
    correlator.tick()
    closing = time.monotonic()
    correlator.close()
    assert time.monotonic() - closing < CLOSE_TIMEOUT + 1
