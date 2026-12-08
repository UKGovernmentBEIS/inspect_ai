import json
import os
import struct

import pytest

from inspect_ai.util import ExecResult
from inspect_ai.util._sandbox.docker import _engine_api
from inspect_ai.util._sandbox.docker._engine_api import (
    Demultiplexed,
    EngineAPIError,
    StreamFrame,
    context_endpoint_host,
    demultiplex,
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


def _frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


def test_engine_api_demultiplex_routes_streams() -> None:
    buffer = (
        _frame(1, b"out\n")
        + _frame(2, b"err\n")
        + _frame(0, b"stdin echo")
        + _frame(1, b"")
    )
    assert demultiplex(buffer) == Demultiplexed(
        frames=[
            StreamFrame("stdout", b"out\n"),
            StreamFrame("stderr", b"err\n"),
            StreamFrame("stdout", b"stdin echo"),
            StreamFrame("stdout", b""),
        ],
        remainder=b"",
    )


@pytest.mark.parametrize("cut", range(0, 21))
def test_engine_api_demultiplex_keeps_incomplete_frames(cut: int) -> None:
    buffer = _frame(1, b"hello") + _frame(2, b"world!!")
    first = demultiplex(buffer[:cut])
    second = demultiplex(first.remainder + buffer[cut:])
    assert second.remainder == b""
    assert first.frames + second.frames == [
        StreamFrame("stdout", b"hello"),
        StreamFrame("stderr", b"world!!"),
    ]


def test_engine_api_demultiplex_large_frame() -> None:
    payload = bytes(range(256)) * 4096
    result = demultiplex(_frame(1, payload) + _frame(2, b"x")[:3])
    assert result.frames == [StreamFrame("stdout", payload)]
    assert result.remainder == _frame(2, b"x")[:3]


def test_engine_api_demultiplex_raises_for_daemon_error_frame() -> None:
    with pytest.raises(EngineAPIError, match="exec failed"):
        demultiplex(_frame(1, b"ok") + _frame(3, b"exec failed"))


def test_engine_api_demultiplex_raises_for_unknown_stream() -> None:
    with pytest.raises(EngineAPIError, match="Unknown stream type 7"):
        demultiplex(_frame(7, b"?"))
