"""Telemetry on Docker execs, with the CLI and the Engine API client replaced."""

import json
import re
from pathlib import Path
from typing import Any, Literal

import pytest
from test_helpers.sandbox import CannedSandbox

from inspect_ai._telemetry import _registrations
from inspect_ai._telemetry._context import ExecContext
from inspect_ai._telemetry._ids import traceparent
from inspect_ai._telemetry._settings import AGENT_TELEMETRY_ENV, EXEC_REGISTRATIONS_ENV
from inspect_ai.event._sandbox import SandboxEvent
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.util import ExecResult, SandboxTimeoutError
from inspect_ai.util._sandbox.docker import docker as docker_module
from inspect_ai.util._sandbox.docker._engine_api import EngineExecResult
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.docker.util import ComposeProject
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._span import current_span_id, span

MARKER = re.compile(r"[0-9a-f]{32}")


class FakeDocker:
    """Records the environment of each exec on either path."""

    def __init__(self, path: Literal["cli", "api"], returncode: int = 0) -> None:
        self.path = path
        self.returncode = returncode
        self.report_start = True
        """Whether the API exec reports its PID while it runs."""
        self.envs: list[dict[str, str]] = []
        self.polls_pid: list[bool] = []
        """Whether each API exec was asked to report its PID while it runs."""
        self.error: BaseException | None = None

    async def compose_exec(self, command: list[str], **kwargs: Any) -> ExecResult[str]:
        if self.error is not None:
            raise self.error
        env: dict[str, str] = {}
        for flag, value in zip(command, command[1:]):
            if flag == "--env":
                key, _, val = value.partition("=")
                env[key] = val
        self.envs.append(env)
        return ExecResult(
            success=self.returncode == 0,
            returncode=self.returncode,
            stdout="",
            stderr="",
        )

    async def find_container(
        self, socket_path: str, project: str, service: str
    ) -> str | None:
        return "c" * 64

    async def exec_in_container(
        self, socket_path: str, container_id: str, cmd: list[str], **kwargs: Any
    ) -> EngineExecResult:
        if self.error is not None:
            raise self.error
        self.envs.append(dict(kwargs["env"] or {}))
        on_started = kwargs.get("on_started")
        self.polls_pid.append(on_started is not None)
        if self.report_start and on_started is not None:
            on_started(4242, "exec-1")
        return EngineExecResult(
            returncode=self.returncode,
            stdout=b"",
            stderr=b"",
            pid=4242,
            exec_id="exec-1",
        )


@pytest.fixture(autouse=True)
def telemetry_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AGENT_TELEMETRY_ENV, "1")


@pytest.fixture(params=["cli", "api"])
def docker(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> FakeDocker:
    fake = FakeDocker(request.param)

    async def endpoint() -> str:
        return "/fake/docker.sock"

    monkeypatch.setenv("INSPECT_DOCKER_EXEC", request.param)
    monkeypatch.setattr(docker_module, "docker_endpoint", endpoint)
    monkeypatch.setattr(docker_module, "compose_exec", fake.compose_exec)
    monkeypatch.setattr(docker_module, "find_container", fake.find_container)
    monkeypatch.setattr(docker_module, "exec_in_container", fake.exec_in_container)
    return fake


def sandbox() -> DockerSandboxEnvironment:
    return DockerSandboxEnvironment(
        service="default",
        project=ComposeProject(
            name="proj", config=None, sample_id=1, epoch=1, env=None
        ),
        working_dir="/work",
    )


async def test_each_exec_gets_a_new_marker(docker: FakeDocker) -> None:
    env = sandbox()
    await env.exec(["true"])
    await env.exec(["true"], env={"A": "1"})
    first, second = docker.envs
    assert MARKER.fullmatch(first["INSPECT_EXEC_ID"])
    assert MARKER.fullmatch(second["INSPECT_EXEC_ID"])
    assert first["INSPECT_EXEC_ID"] != second["INSPECT_EXEC_ID"]
    assert second["A"] == "1"


async def test_the_marker_replaces_a_callers_value(docker: FakeDocker) -> None:
    await sandbox().exec(["true"], env={"INSPECT_EXEC_ID": "chosen"})
    assert MARKER.fullmatch(docker.envs[0]["INSPECT_EXEC_ID"])


@pytest.fixture
def registrations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "registrations.jsonl"
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, str(path))
    monkeypatch.setattr(_registrations, "_failed_paths", set())
    return path


def read_records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


async def test_execs_are_registered_with_spans_and_pid(
    docker: FakeDocker, registrations: Path
) -> None:
    async with span("researcher", type="agent"):
        agent_span = current_span_id()
        async with span("bash", type="tool"):
            tool_span = current_span_id()
            await sandbox().exec(["true"])

    records = read_records(registrations)
    marker = docker.envs[0]["INSPECT_EXEC_ID"]
    if docker.path == "api":
        registered, started, finished = records
        assert started == {
            "type": "exec_started",
            "marker": marker,
            "time": started["time"],
            "pid": 4242,
            "exec_id": "exec-1",
            "container_id": "c" * 64,
        }
    else:
        registered, finished = records
    assert registered["type"] == "register"
    assert registered["marker"] == marker
    assert registered["span_id"] == tool_span
    assert registered["agent_span_id"] == agent_span
    assert registered["sandbox"] == "docker"
    assert registered["project"] == "proj"
    assert registered["service"] == "default"
    assert registered["exec_path"] == docker.path
    assert registered["sample_uuid"] is None
    assert finished["type"] == "exec_finished"
    assert finished["marker"] == marker
    assert finished["exit_code"] == 0
    assert finished["error"] is None
    if docker.path == "api":
        assert finished["pid"] == 4242
        assert finished["exec_id"] == "exec-1"
        assert finished["container_id"] == "c" * 64
    else:
        assert finished["pid"] is None
        assert finished["exec_id"] is None
        assert finished["container_id"] is None


async def test_an_api_exec_that_ends_before_its_pid_is_seen_still_reports_its_start(
    docker: FakeDocker, registrations: Path
) -> None:
    if docker.path == "cli":
        pytest.skip("only the API path has a PID")
    docker.report_start = False
    await sandbox().exec(["true"])
    types = [(r["type"], r.get("pid")) for r in read_records(registrations)]
    assert types == [
        ("register", None),
        ("exec_started", 4242),
        ("exec_finished", 4242),
    ]


async def test_failed_commands_record_their_exit_code(
    docker: FakeDocker, registrations: Path
) -> None:
    docker.returncode = 3
    result = await sandbox().exec(["false"])
    assert result.returncode == 3
    assert read_records(registrations)[-1]["exit_code"] == 3


async def test_an_exec_that_raises_is_recorded_as_finished(
    docker: FakeDocker, registrations: Path
) -> None:
    docker.error = TimeoutError("no answer")
    with pytest.raises(SandboxTimeoutError):
        await sandbox().exec(["sleep", "1"], timeout=1)
    registered, finished = read_records(registrations)
    assert finished["marker"] == registered["marker"]
    assert finished["error"] == "TimeoutError"
    assert finished["exit_code"] is None
    assert finished["pid"] is None


async def test_a_failing_sink_does_not_fail_the_exec(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, str(tmp_path))
    monkeypatch.setattr(_registrations, "_failed_paths", set())
    assert (await sandbox().exec(["true"])).success


def in_sample(monkeypatch: pytest.MonkeyPatch, span_id: str | None) -> None:
    context = ExecContext(
        sample_uuid="sample-uuid",
        eval_id="eval-id",
        run_id="run-id",
        epoch=1,
        span_id=span_id,
        agent_span_id=None,
    )
    monkeypatch.setattr(docker_module, "current_exec_context", lambda: context)


async def test_traceparent_has_the_current_span_as_parent(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_sample(monkeypatch, "tool-span")
    await sandbox().exec(["true"])
    assert docker.envs[0]["TRACEPARENT"] == traceparent("sample-uuid", "tool-span")


async def test_no_traceparent_outside_a_sample_or_span(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sandbox().exec(["true"])
    in_sample(monkeypatch, None)
    await sandbox().exec(["true"])
    assert ["TRACEPARENT" in env for env in docker.envs] == [False, False]


async def test_a_callers_traceparent_is_kept(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_sample(monkeypatch, "tool-span")
    caller = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"
    await sandbox().exec(["true"], env={"TRACEPARENT": caller})
    assert docker.envs[0]["TRACEPARENT"] == caller


def sandbox_events(transcript: Transcript) -> list[SandboxEvent]:
    return [e for e in transcript.events if isinstance(e, SandboxEvent)]


async def test_sandbox_events_have_the_marker_and_pid(docker: FakeDocker) -> None:
    transcript = Transcript()
    init_transcript(transcript)
    await SandboxEnvironmentProxy(sandbox()).exec(["true"], env={"A": "1"})
    (event,) = sandbox_events(transcript)
    marker = docker.envs[0]["INSPECT_EXEC_ID"]
    if docker.path == "api":
        assert event.metadata == {"exec_marker": marker, "host_pid": 4242}
    else:
        assert event.metadata == {"exec_marker": marker}
    # The marker is not one of the caller's options.
    assert event.options == {"env": {"A": "1"}}


async def test_other_providers_add_no_metadata() -> None:
    transcript = Transcript()
    init_transcript(transcript)
    result = ExecResult(success=True, returncode=0, stdout="", stderr="")
    await SandboxEnvironmentProxy(CannedSandbox.returning(result)).exec(["true"])
    (event,) = sandbox_events(transcript)
    assert event.metadata is None


def telemetry_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AGENT_TELEMETRY_ENV)


@pytest.mark.parametrize("value", ["true", "YES"])
async def test_the_switch_accepts_true_and_yes(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(AGENT_TELEMETRY_ENV, value)
    await sandbox().exec(["true"])
    assert "INSPECT_EXEC_ID" in docker.envs[0]


@pytest.mark.parametrize("value", [None, "", "0", "false"])
async def test_switch_off_leaves_the_exec_environment_unchanged(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    in_sample(monkeypatch, "tool-span")
    if value is None:
        telemetry_off(monkeypatch)
    else:
        monkeypatch.setenv(AGENT_TELEMETRY_ENV, value)
    await sandbox().exec(["true"])
    await sandbox().exec(["true"], env={"A": "1"})
    assert docker.envs == [{}, {"A": "1"}]


async def test_switch_off_writes_no_registrations(
    docker: FakeDocker, registrations: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    telemetry_off(monkeypatch)
    await sandbox().exec(["true"])
    assert not registrations.exists()


async def test_switch_off_adds_no_event_metadata(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    telemetry_off(monkeypatch)
    transcript = Transcript()
    init_transcript(transcript)
    await SandboxEnvironmentProxy(sandbox()).exec(["true"])
    (event,) = sandbox_events(transcript)
    assert event.metadata is None


@pytest.mark.parametrize("docker", ["api"], indirect=True)
async def test_the_pid_is_polled_only_when_registrations_are_recorded(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(EXEC_REGISTRATIONS_ENV, raising=False)
    await sandbox().exec(["true"])
    monkeypatch.setenv(EXEC_REGISTRATIONS_ENV, str(tmp_path / "registrations.jsonl"))
    await sandbox().exec(["true"])
    monkeypatch.delenv(EXEC_REGISTRATIONS_ENV)
    records: list[object] = []
    _registrations.add_registration_listener(records.append)
    try:
        await sandbox().exec(["true"])
    finally:
        _registrations.remove_registration_listener(records.append)
    telemetry_off(monkeypatch)
    await sandbox().exec(["true"])
    assert docker.polls_pid == [False, True, True, False]
