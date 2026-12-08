import json
import os

import pytest

from inspect_ai.util import ExecResult
from inspect_ai.util._sandbox.docker import _engine_api
from inspect_ai.util._sandbox.docker._engine_api import (
    context_endpoint_host,
    docker_endpoint,
    unix_socket_path,
)


def _inspect_output(host: object) -> str:
    return json.dumps(
        [
            {
                "Name": "lima-telemetry",
                "Metadata": {},
                "Endpoints": {"docker": {"Host": host, "SkipTLSVerify": False}},
                "TLSMaterial": {},
            }
        ]
    )


@pytest.mark.parametrize(
    "output,expected",
    [
        (_inspect_output("unix:///var/run/docker.sock"), "unix:///var/run/docker.sock"),
        (_inspect_output("tcp://10.0.0.1:2376"), "tcp://10.0.0.1:2376"),
        (_inspect_output(""), None),
        (_inspect_output(None), None),
        (json.dumps([{"Name": "x", "Endpoints": {}}]), None),
        (json.dumps([{"Name": "x", "Endpoints": {"docker": "unix:///x"}}]), None),
        (json.dumps([]), None),
        (json.dumps({"Name": "x"}), None),
    ],
)
def test_engine_api_context_endpoint_host(output: str, expected: str | None) -> None:
    assert context_endpoint_host(output) == expected


@pytest.mark.parametrize(
    "host,expected",
    [
        ("unix:///var/run/docker.sock", "/var/run/docker.sock"),
        (
            "unix:///Users/me/.lima/telemetry/sock/docker.sock",
            "/Users/me/.lima/telemetry/sock/docker.sock",
        ),
        ("unix://relative.sock", None),
        ("tcp://10.0.0.1:2376", None),
        ("ssh://user@host", None),
        ("npipe:////./pipe/docker_engine", None),
        ("fd://", None),
        (None, None),
    ],
)
def test_engine_api_unix_socket_path(host: str | None, expected: str | None) -> None:
    assert unix_socket_path(host) == expected


@pytest.fixture
def no_cached_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_engine_api, "_endpoints", {})


@pytest.mark.usefixtures("no_cached_endpoints")
async def test_engine_api_endpoint_inspected_once_per_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str | None, str | None]] = []

    async def fake_subprocess(*args: object, **kwargs: object) -> ExecResult[str]:
        calls.append((os.environ.get("DOCKER_HOST"), os.environ.get("DOCKER_CONTEXT")))
        return ExecResult(
            success=True,
            returncode=0,
            stdout=_inspect_output("unix:///run/docker.sock"),
            stderr="",
        )

    monkeypatch.setattr(_engine_api, "subprocess", fake_subprocess)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("DOCKER_CONTEXT", "one")
    assert await docker_endpoint() == "/run/docker.sock"
    assert await docker_endpoint() == "/run/docker.sock"
    monkeypatch.setenv("DOCKER_CONTEXT", "two")
    assert await docker_endpoint() == "/run/docker.sock"
    assert calls == [(None, "one"), (None, "two")]


@pytest.mark.usefixtures("no_cached_endpoints")
@pytest.mark.parametrize(
    "result",
    [
        ExecResult(
            success=True,
            returncode=0,
            stdout=_inspect_output("ssh://user@host"),
            stderr="",
        ),
        ExecResult(
            success=False,
            returncode=1,
            stdout="",
            stderr='context "nope": context not found',
        ),
    ],
    ids=["ssh", "unknown-context"],
)
async def test_engine_api_endpoint_falls_back_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, result: ExecResult[str]
) -> None:
    async def fake_subprocess(*args: object, **kwargs: object) -> ExecResult[str]:
        return result

    messages: list[str] = []
    monkeypatch.setattr(_engine_api, "subprocess", fake_subprocess)
    monkeypatch.setattr(
        _engine_api.logger, "debug", lambda msg, *a, **k: messages.append(str(msg))
    )
    assert await docker_endpoint() is None
    assert await docker_endpoint() is None
    assert len(messages) == 1
