import json
import logging
from pathlib import Path

import pytest

from inspect_ai._telemetry import _registrations
from inspect_ai._telemetry._context import ExecContext, current_exec_context
from inspect_ai._telemetry._registrations import (
    ExecFinished,
    ExecRegistration,
    exec_finished,
    register_exec,
)
from inspect_ai._telemetry._settings import EXEC_REGISTRATIONS_ENV
from inspect_ai.util._span import current_span_id, span

CONTEXT = ExecContext(
    sample_uuid="sample-uuid",
    eval_id="eval-id",
    run_id="run-id",
    epoch=2,
    span_id="tool-span",
    agent_span_id="agent-span",
)


@pytest.fixture(autouse=True)
def reset_logged_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_registrations, "_failed_paths", set())


def read_records(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_nothing_is_recorded_without_a_sink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(EXEC_REGISTRATIONS_ENV, raising=False)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("record built without a sink")

    monkeypatch.setattr(_registrations, "ExecRegistration", fail)
    monkeypatch.setattr(_registrations, "ExecFinished", fail)
    register_exec("m", CONTEXT, sandbox="docker")
    exec_finished("m", exit_code=0)


def test_records_are_appended_as_json_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "registrations.jsonl"
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, str(path))

    register_exec(
        "marker-1",
        CONTEXT,
        sandbox="docker",
        project="inspect-task-iabc",
        service="default",
        exec_path="api",
    )
    exec_finished(
        "marker-1", exit_code=0, pid=4242, exec_id="exec-1", container_id="c" * 64
    )
    exec_finished("marker-2", error="TimeoutError")

    records = read_records(path)
    assert [r["type"] for r in records] == [
        "register",
        "exec_finished",
        "exec_finished",
    ]
    registration = ExecRegistration.model_validate(records[0])
    assert registration.marker == "marker-1"
    assert registration.sample_uuid == "sample-uuid"
    assert registration.eval_id == "eval-id"
    assert registration.run_id == "run-id"
    assert registration.epoch == 2
    assert registration.span_id == "tool-span"
    assert registration.agent_span_id == "agent-span"
    assert registration.project == "inspect-task-iabc"
    assert registration.service == "default"
    assert registration.exec_path == "api"
    assert registration.time.tzinfo is not None
    finished = ExecFinished.model_validate(records[1])
    assert (finished.exit_code, finished.pid, finished.exec_id) == (0, 4242, "exec-1")
    assert finished.container_id == "c" * 64
    assert finished.error is None
    failed = ExecFinished.model_validate(records[2])
    assert (failed.exit_code, failed.pid, failed.error) == (None, None, "TimeoutError")


def test_file_uris_are_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "registrations.jsonl"
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, path.as_uri())
    register_exec("m", CONTEXT, sandbox="docker")
    assert read_records(path)[0]["marker"] == "m"


@pytest.mark.parametrize("sink", ["directory", "s3://bucket/registrations.jsonl"])
def test_write_failures_are_logged_once_and_not_raised(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    sink: str,
) -> None:
    path = str(tmp_path) if sink == "directory" else sink
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, path)
    with caplog.at_level(logging.WARNING, logger=_registrations.__name__):
        register_exec("m", CONTEXT, sandbox="docker")
        exec_finished("m", exit_code=0)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert path in warnings[0].getMessage()


def test_context_outside_a_sample_has_no_sample_ids() -> None:
    context = current_exec_context()
    assert context.sample_uuid is None
    assert context.eval_id is None
    assert context.epoch is None


async def test_context_has_the_innermost_and_agent_spans() -> None:
    async with span("researcher", type="agent"):
        agent_span = current_span_id()
        async with span("bash", type="tool"):
            tool_span = current_span_id()
            context = current_exec_context()
    assert context.span_id == tool_span
    assert context.agent_span_id == agent_span
    assert tool_span != agent_span
