"""Telemetry on Docker execs, with the CLI and the Engine API client replaced."""

import re
from typing import Any, Literal

import pytest

from inspect_ai.util import ExecResult
from inspect_ai.util._sandbox.docker import docker as docker_module
from inspect_ai.util._sandbox.docker._engine_api import EngineExecResult
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.docker.util import ComposeProject

MARKER = re.compile(r"[0-9a-f]{32}")


class FakeDocker:
    """Records the environment of each exec on either path."""

    def __init__(self, path: Literal["cli", "api"], returncode: int = 0) -> None:
        self.path = path
        self.returncode = returncode
        self.envs: list[dict[str, str]] = []

    async def compose_exec(self, command: list[str], **kwargs: Any) -> ExecResult[str]:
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
        self.envs.append(dict(kwargs["env"]))
        return EngineExecResult(
            returncode=self.returncode,
            stdout=b"",
            stderr=b"",
            pid=4242,
            exec_id="exec-1",
        )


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
