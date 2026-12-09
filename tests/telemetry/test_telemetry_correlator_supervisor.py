"""The correlator's startup checks and its supervisor."""

from pathlib import Path
from typing import Any

import pytest

from inspect_ai import Task, eval
from inspect_ai._telemetry._settings import AGENT_TELEMETRY_ENV, CORRELATOR_ENV
from inspect_ai._telemetry.correlator import _hooks as correlator_hooks
from inspect_ai._telemetry.correlator._source import TETRAGON_SOURCE_ENV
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
