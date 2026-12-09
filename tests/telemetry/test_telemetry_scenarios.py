"""Runs the prototype's scenario tasks in Docker and checks their exec registrations."""

import json
from pathlib import Path
from typing import Any

import pytest
from test_helpers.utils import skip_if_no_docker

from inspect_ai import Task, eval
from inspect_ai._telemetry._ids import traceparent
from inspect_ai._telemetry._settings import AGENT_TELEMETRY_ENV, EXEC_REGISTRATIONS_ENV
from inspect_ai.dataset import Sample
from inspect_ai.event import SandboxEvent, SpanBeginEvent, ToolEvent
from inspect_ai.log import EvalSample
from inspect_ai.solver import Generate, Solver, TaskState, solver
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
