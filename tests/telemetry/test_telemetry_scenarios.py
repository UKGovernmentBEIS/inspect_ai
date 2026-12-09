"""Runs the prototype's scenario tasks in Docker and checks their exec registrations."""

import io
import json
import os
import re
import signal
import subprocess as sp
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, NamedTuple

import anyio
import httpx
import pytest
from test_helpers.utils import is_docker_installed, skip_if_no_docker

from inspect_ai import Task, eval
from inspect_ai._telemetry._ids import (
    otel_sample_span_id,
    otel_span_id,
    otel_trace_id,
    traceparent,
)
from inspect_ai._telemetry._settings import (
    AGENT_TELEMETRY_ENV,
    CORRELATOR_ENV,
    EXEC_REGISTRATIONS_ENV,
)
from inspect_ai._telemetry.correlator._attribute import accept_roots
from inspect_ai._telemetry.correlator._hooks import current_supervisor
from inspect_ai._telemetry.correlator._registry import (
    build_registry,
    read_registrations,
)
from inspect_ai._telemetry.correlator._tetragon import parse_events
from inspect_ai._telemetry.otel._mapping import SAMPLE_SPAN_NAME
from inspect_ai.agent import react
from inspect_ai.dataset import Sample
from inspect_ai.event import SandboxEvent, SpanBeginEvent, ToolEvent
from inspect_ai.log import EvalSample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import Tool, bash, tool
from inspect_ai.util import subprocess

SCENARIOS = (
    Path(__file__).parents[2]
    / "prototypes"
    / "agent_telemetry"
    / "tasks"
    / "scenarios.py"
)

# Scripted bash calls per scenario.
BASH_CALLS = {
    "hello": 1,
    "curl": 1,
    "pip": 1,
    "socket": 1,
    "background": 2,
    "forge": 2,
    "replace_timeout": 2,
    "io_uring": 1,
    "parallel": 2,
    "handoff": 1,
}


def run_scenario(
    name: str, path: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[EvalSample, list[dict[str, Any]]]:
    registrations = tmp_path / "registrations.jsonl"
    monkeypatch.setenv("INSPECT_DOCKER_EXEC", path)
    monkeypatch.setenv(AGENT_TELEMETRY_ENV, "1")
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, str(registrations))
    (log,) = eval(f"{SCENARIOS}@{name}", log_dir=str(tmp_path / "logs"))
    assert log.status == "success", log.error
    assert log.samples is not None
    (sample,) = log.samples
    records = [json.loads(line) for line in registrations.read_text().splitlines()]
    return sample, records


def agent_span(sample: EvalSample, span_id: str | None) -> str | None:
    """The nearest agent span at or above `span_id`."""
    spans = {e.id: e for e in sample.events if isinstance(e, SpanBeginEvent)}
    while span_id is not None:
        span = spans[span_id]
        if span.type == "agent":
            return span_id
        span_id = span.parent_id
    return None


@skip_if_no_docker
@pytest.mark.slow
@pytest.mark.parametrize(
    "name,path",
    [(name, "api") for name in BASH_CALLS] + [("hello", "cli"), ("parallel", "cli")],
)
def test_scenario_registrations(
    name: str, path: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample, records = run_scenario(name, path, monkeypatch, tmp_path)

    # The script ran as written: mockllm's default reply would add calls.
    tool_events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert [e.function for e in tool_events].count("bash") == BASH_CALLS[name]
    assert all(e.error is None for e in tool_events)

    registered = {r["marker"]: r for r in records if r["type"] == "register"}
    started = {r["marker"]: r for r in records if r["type"] == "exec_started"}
    finished = {r["marker"]: r for r in records if r["type"] == "exec_finished"}
    assert len(registered) + len(started) + len(finished) == len(records)
    assert registered.keys() == finished.keys()
    assert started.keys() == (registered.keys() if path == "api" else set())
    for record in registered.values():
        assert record["sample_uuid"] == sample.uuid
        assert record["epoch"] == 1
        assert record["exec_path"] == path

    # Each sandbox event, including Inspect's own setup execs, matches a registration.
    sandbox_events = [
        e for e in sample.events if isinstance(e, SandboxEvent) and e.action == "exec"
    ]
    assert len(sandbox_events) == len(registered)
    bash_spans: list[str] = []
    for event in sandbox_events:
        assert event.metadata is not None
        marker = event.metadata["exec_marker"]
        record, done = registered[marker], finished[marker]
        assert record["span_id"] == event.span_id
        assert record["agent_span_id"] == agent_span(sample, event.span_id)
        assert done["exit_code"] == event.result
        if path == "api":
            assert done["pid"] == event.metadata["host_pid"]
            assert done["pid"] > 0
            assert done["container_id"]
            assert started[marker]["pid"] == done["pid"]
            assert started[marker]["container_id"] == done["container_id"]
            assert record["time"] <= started[marker]["time"] <= done["time"]
        else:
            assert "host_pid" not in event.metadata
            assert done["pid"] is None
        if (event.cmd or "").startswith("bash --login"):
            assert event.span_id is not None
            bash_spans.append(event.span_id)

    # bash's exec runs in its tool span, not a span nested inside it.
    spans = {e.id: e for e in sample.events if isinstance(e, SpanBeginEvent)}
    assert len(bash_spans) == BASH_CALLS[name]
    assert all(spans[s].type == "tool" and spans[s].name == "bash" for s in bash_spans)

    if name == "hello":
        (bash_event,) = [e for e in tool_events if e.function == "bash"]
        (bash_exec,) = [e for e in sandbox_events if e.span_id == bash_spans[0]]
        assert bash_exec.metadata is not None
        marker = bash_exec.metadata["exec_marker"]
        assert sample.uuid is not None
        expected = traceparent(sample.uuid, bash_spans[0])
        assert f"marker={marker} traceparent={expected}" in str(bash_event.result)
    if name == "handoff":
        (bash_exec,) = [e for e in sandbox_events if e.span_id == bash_spans[0]]
        assert bash_exec.metadata is not None
        researcher = registered[bash_exec.metadata["exec_marker"]]["agent_span_id"]
        assert spans[researcher].name == "researcher"


@solver
def container_labels() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        result = await subprocess(
            [
                "docker",
                "ps",
                "--filter",
                f"label=inspect.sample_uuid={state.uuid}",
                "--format",
                "{{json .Labels}}",
            ]
        )
        state.metadata["labels"] = result.stdout
        return state

    return solve


@skip_if_no_docker
@pytest.mark.slow
def test_sample_containers_have_inspect_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(AGENT_TELEMETRY_ENV, "1")
    task = Task(
        dataset=[Sample(input="x")], solver=container_labels(), sandbox="docker"
    )
    (log,) = eval(task, model="mockllm/model", log_dir=str(tmp_path))
    assert log.status == "success", log.error
    assert log.samples is not None
    (sample,) = log.samples
    labels = dict(
        label.split("=", 1)
        for label in json.loads(sample.metadata["labels"]).split(",")
        if label.startswith("inspect.")
    )
    assert labels == {
        "inspect.sample_uuid": sample.uuid,
        "inspect.eval_id": log.eval.eval_id,
        "inspect.run_id": log.eval.run_id,
        "inspect.epoch": "1",
    }


# The live pipeline: Inspect's exporter, the correlator and Tetragon, with the
# telemetry stack's collector and Jaeger. Needs the telemetry VM's Docker
# context and the stack running (prototypes/agent_telemetry/stack).

STACK = SCENARIOS.parents[1] / "stack" / "compose.yaml"
JAEGER = "http://localhost:16686"
OTLP = "http://localhost:4318"


def stack_running(tetragon: bool) -> bool:
    try:
        httpx.get(f"{JAEGER}/api/v3/services", timeout=2).raise_for_status()
    except httpx.HTTPError:
        return False
    if not tetragon:
        return True
    result = sp.run(
        ["docker", "exec", "tetragon", "tetra", "status"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    return "running" in result.stdout


def require_stack(tetragon: bool = True) -> None:
    """Skip unless the stack is running; checked in the test, not at collection."""
    if not is_docker_installed() or not stack_running(tetragon):
        pytest.skip(
            "Needs the telemetry stack (Jaeger, and Tetragon) on the Docker host."
        )


class JaegerSpan(NamedTuple):
    name: str
    span_id: str
    parent_id: str | None
    service: str
    emitter: str | None
    attributes: dict[str, Any]
    start: int
    end: int
    error: bool


def jaeger_spans(sample_uuid: str) -> list[JaegerSpan]:
    now = datetime.now(timezone.utc)
    response = httpx.get(
        f"{JAEGER}/api/v3/traces",
        params={
            "query.service_name": "inspect_ai",
            "query.start_time_min": (now - timedelta(hours=1)).isoformat(),
            "query.start_time_max": (now + timedelta(minutes=5)).isoformat(),
            "query.attributes": json.dumps({"inspect.sample.uuid": sample_uuid}),
        },
        timeout=10,
    )
    if response.status_code == 404:
        return []
    response.raise_for_status()
    spans: list[JaegerSpan] = []
    for resource in response.json()["result"]["resourceSpans"]:
        resource_attributes = {
            a["key"]: a["value"].get("stringValue")
            for a in resource["resource"]["attributes"]
        }
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                spans.append(
                    JaegerSpan(
                        name=span["name"],
                        span_id=span["spanId"],
                        parent_id=span.get("parentSpanId") or None,
                        service=resource_attributes["service.name"],
                        emitter=resource_attributes.get("inspect.emitter"),
                        attributes={
                            a["key"]: next(iter(a["value"].values()))
                            for a in span.get("attributes", [])
                        },
                        start=int(span["startTimeUnixNano"]),
                        end=int(span["endTimeUnixNano"]),
                        # OTLP JSON gives enums as integers; 2 is ERROR.
                        error=span.get("status", {}).get("code")
                        in (2, "STATUS_CODE_ERROR"),
                    )
                )
    return spans


def wait_for_spans(
    sample_uuid: str, ready: Callable[[list[JaegerSpan]], bool], timeout: float = 30
) -> list[JaegerSpan]:
    deadline = time.monotonic() + timeout
    while True:
        spans = jaeger_spans(sample_uuid)
        if ready(spans) or time.monotonic() > deadline:
            return spans
        time.sleep(1)


def live_pipeline(monkeypatch: pytest.MonkeyPatch, *, correlator: bool) -> None:
    monkeypatch.setenv("INSPECT_OTEL_ENABLED", "1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", OTLP)
    monkeypatch.setenv(CORRELATOR_ENV, "1" if correlator else "")


def process_spans(spans: list[JaegerSpan]) -> list[JaegerSpan]:
    return [s for s in spans if "inspect.process.exec_id" in s.attributes]


def tool_spans(sample: EvalSample, function: str) -> list[str]:
    """OTel span IDs of the sample's tool spans for `function`, in order."""
    assert sample.uuid is not None
    return [
        otel_span_id(sample.uuid, e.id)
        for e in sample.events
        if isinstance(e, SpanBeginEvent) and e.type == "tool" and e.name == function
    ]


def check_roots(
    sample: EvalSample, spans: list[JaegerSpan], bash_spans: list[str] | None = None
) -> None:
    """Each bash call's root process is a span under its tool span, with its marker and PID."""
    assert sample.uuid is not None
    by_tool_span = {
        otel_span_id(sample.uuid, e.span_id): e
        for e in sample.events
        if isinstance(e, SandboxEvent) and e.action == "exec" and e.span_id is not None
    }
    for tool_span in bash_spans or tool_spans(sample, "bash"):
        event = by_tool_span[tool_span]
        assert event.metadata is not None
        (root,) = [
            s
            for s in process_spans(spans)
            if s.parent_id == tool_span
            and s.attributes["inspect.attribution"] == "root"
        ]
        assert root.name == "timeout"
        assert root.attributes["inspect.exec.marker"] == event.metadata["exec_marker"]
        assert int(root.attributes["process.pid"]) == event.metadata["host_pid"]
        children = [s for s in process_spans(spans) if s.parent_id == tool_span]
        assert "bash" in {s.name for s in children}


@pytest.mark.slow
@pytest.mark.parametrize("name", ["hello", "pip", "background", "forge"])
def test_correlated_scenario_has_process_spans_under_its_tool_spans(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    require_stack()
    live_pipeline(monkeypatch, correlator=True)
    sample, _ = run_scenario(name, "api", monkeypatch, tmp_path)
    assert sample.uuid is not None
    bash_spans = tool_spans(sample, "bash")
    sample_span = otel_sample_span_id(sample.uuid)

    def ready(spans: list[JaegerSpan]) -> bool:
        parents = {s.parent_id for s in process_spans(spans)}
        return set(bash_spans) <= parents and any(
            s.name == SAMPLE_SPAN_NAME for s in spans
        )

    spans = wait_for_spans(sample.uuid, ready)
    check_roots(sample, spans)
    processes = process_spans(spans)
    assert {(s.service, s.emitter) for s in processes} == {("inspect_ai", "correlator")}
    assert {
        s.emitter for s in spans if "inspect.process.exec_id" not in s.attributes
    } == {"harness"}
    assert not [s for s in spans if s.name == "inspect_root_missing"]
    (root,) = [s for s in spans if s.name == SAMPLE_SPAN_NAME]
    assert root.attributes["inspect.telemetry.complete"] is True

    # Processes of Inspect's own execs in the `init` span, which hooks don't
    # see, are the only ones whose parent isn't in the trace.
    span_ids = {s.span_id for s in spans}
    init_spans = {
        otel_span_id(sample.uuid, e.id)
        for e in sample.events
        if isinstance(e, SpanBeginEvent) and e.name == "init"
    }
    assert {s.parent_id for s in processes} - span_ids <= init_spans
    assert {s.attributes["inspect.attribution"] for s in processes} <= {
        "root",
        "descendant",
        "sample_only",
        "forged_marker",
    }

    if name == "pip":
        under_pip = [s for s in processes if s.parent_id == bash_spans[0]]
        assert len(under_pip) >= 4
    if name == "background":
        # The nohup orphan was reparented to the container's init.
        (touch,) = [s for s in processes if s.name == "touch"]
        assert touch.parent_id == sample_span
        assert touch.attributes["inspect.attribution"] == "sample_only"
    if name == "forge":
        # `env INSPECT_EXEC_ID=<first marker> /bin/true` in the second call.
        (forged,) = [
            s
            for s in processes
            if s.attributes["inspect.attribution"] == "forged_marker"
            and s.parent_id == bash_spans[1]
        ]
        assert forged.name == "true" and forged.error
        assert any(
            s.attributes["inspect.clone_parent"] is True
            for s in processes
            if s.parent_id == bash_spans[0]
        )


@pytest.mark.slow
def test_traceparent_in_an_exec_is_the_exported_tool_span(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    require_stack(tetragon=False)
    live_pipeline(monkeypatch, correlator=False)
    sample, _ = run_scenario("hello", "api", monkeypatch, tmp_path)
    assert sample.uuid is not None
    (bash_event,) = [
        e for e in sample.events if isinstance(e, ToolEvent) and e.function == "bash"
    ]
    match = re.search(r"traceparent=(\S+)", str(bash_event.result))
    assert match is not None
    spans = wait_for_spans(
        sample.uuid, lambda spans: any(s.name == "execute_tool bash" for s in spans)
    )
    (tool,) = [s for s in spans if s.name == "execute_tool bash"]
    trace_id = otel_trace_id(sample.uuid)
    assert match.group(1) == f"00-{trace_id}-{tool.span_id}-01"


@tool
def kill_correlator() -> Tool:
    async def execute() -> str:
        """Kill the correlator's child process and wait for its replacement."""
        supervisor = current_supervisor()
        assert supervisor is not None and supervisor.child_pid is not None
        readies = supervisor.readies
        os.kill(supervisor.child_pid, signal.SIGKILL)
        with anyio.fail_after(60):
            while supervisor.readies == readies:
                await anyio.sleep(0.1)
        return "killed"

    return execute


def raw_tetragon_events(container_id: str) -> list[str]:
    """Lines of Tetragon's export for a container, from the collector's filelog copy."""
    archive = sp.run(
        [
            "docker",
            "compose",
            "-f",
            str(STACK),
            "cp",
            "collector:/data/tetragon.jsonl",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        member = tar.extractfile("tetragon.jsonl")
        assert member is not None
        batches = member.read().decode().splitlines()
    prefix = container_id[:31]
    return [
        record["body"]["stringValue"]
        for batch in batches
        for resource in json.loads(batch)["resourceLogs"]
        for scope in resource["scopeLogs"]
        for record in scope["logRecords"]
        if prefix in record["body"].get("stringValue", "")
    ]


@pytest.mark.slow
def test_killing_the_correlator_leaves_a_gap_and_later_execs_attributed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    require_stack()
    live_pipeline(monkeypatch, correlator=True)
    registrations = tmp_path / "registrations.jsonl"
    monkeypatch.setenv("INSPECT_DOCKER_EXEC", "api")
    monkeypatch.setenv(AGENT_TELEMETRY_ENV, "1")
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, str(registrations))
    outputs = [
        ModelOutput.for_tool_call("mockllm/model", "bash", {"command": "echo before"}),
        ModelOutput.for_tool_call("mockllm/model", "kill_correlator", {}),
        ModelOutput.for_tool_call("mockllm/model", "bash", {"command": "echo after"}),
        ModelOutput.for_tool_call("mockllm/model", "bash", {"command": "ls / | wc -l"}),
        ModelOutput.for_tool_call("mockllm/model", "submit", {"answer": "done"}),
    ]
    task = Task(
        dataset=[Sample(input="Run the commands.")],
        solver=react(tools=[bash(timeout=180), kill_correlator()]),
        model=get_model("mockllm/model", custom_outputs=outputs, memoize=False),
        sandbox=("docker", str(SCENARIOS.parent / "compose.yaml")),
    )
    (log,) = eval(task, log_dir=str(tmp_path / "logs"))
    assert log.status == "success", log.error
    assert log.samples is not None
    (sample,) = log.samples
    assert sample.uuid is not None
    (kill,) = [
        e
        for e in sample.events
        if isinstance(e, ToolEvent) and e.function == "kill_correlator"
    ]
    assert kill.error is None
    bash_spans = tool_spans(sample, "bash")
    assert len(bash_spans) == 3

    def ready(spans: list[JaegerSpan]) -> bool:
        parents = {s.parent_id for s in process_spans(spans)}
        return (
            set(bash_spans[1:]) <= parents
            and any(s.name == "telemetry_gap" for s in spans)
            and any(s.name == SAMPLE_SPAN_NAME for s in spans)
        )

    spans = wait_for_spans(sample.uuid, ready)
    # The execs after the restart are attributed.
    check_roots(sample, spans, bash_spans[1:])
    (gap,) = [s for s in spans if s.name == "telemetry_gap"]
    assert gap.parent_id == otel_sample_span_id(sample.uuid)
    assert gap.attributes["inspect.telemetry_gap.reason"] == "correlator_exited"
    assert gap.attributes["inspect.telemetry.complete"] is False
    killed_at = kill.timestamp.timestamp() * 1e9
    assert gap.start <= killed_at <= gap.end
    assert gap.end - gap.start < 20e9
    (root,) = [s for s in spans if s.name == SAMPLE_SPAN_NAME]
    assert root.attributes["inspect.telemetry.complete"] is False

    # The raw export and the registrations fill the gap offline.
    records = read_registrations(registrations.read_text().splitlines())
    registry = build_registry(records)
    with_pid = {m for m, info in registry.execs.items() if info.pid is not None}
    (container_id,) = registry.containers
    deadline = time.monotonic() + 30
    while True:
        events = parse_events(raw_tetragon_events(container_id)).events
        roots = accept_roots(events, registry)
        if with_pid <= roots.accepted.keys() or time.monotonic() > deadline:
            break
        time.sleep(2)
    assert with_pid <= roots.accepted.keys()


def getevents_processes() -> int:
    """`tetra getevents` processes in Tetragon's container."""
    result = sp.run(
        ["docker", "top", "tetragon", "-o", "pid,args"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return sum(
        line.split()[1:3] == ["tetra", "getevents"]
        for line in result.stdout.splitlines()[1:]
    )


def wait_until(condition: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


@pytest.mark.slow
def test_a_killed_correlator_leaves_no_tetra_getevents_running() -> None:
    require_stack()
    before = getevents_processes()
    child = sp.Popen(
        [sys.executable, "-m", "inspect_ai._telemetry.correlator", "live"],
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert json.loads(child.stdout.readline()) == {"type": "ready"}
        assert wait_until(lambda: getevents_processes() == before + 1, 10)
        child.kill()
        child.wait()
        assert wait_until(lambda: getevents_processes() == before, 5)
    finally:
        child.kill()
