import contextlib
import json
import os
import shutil
import struct
import tempfile
from collections.abc import AsyncIterator, Iterator
from urllib.parse import unquote

import anyio
import pytest
from anyio.abc import SocketStream
from anyio.streams.buffered import BufferedByteReceiveStream

from inspect_ai.util import ExecResult
from inspect_ai.util._sandbox.docker import _engine_api
from inspect_ai.util._sandbox.docker._engine_api import (
    DaemonUnreachableError,
    Demultiplexed,
    EngineAPIError,
    EngineExecResult,
    StreamFrame,
    context_endpoint_host,
    demultiplex,
    docker_endpoint,
    exec_in_container,
    find_container,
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


# --- exec client against a fake daemon on a Unix socket --------------------


class _FakeDaemon:
    """Answers the Engine API requests `exec_in_container` makes.

    The exec echoes its stdin to stdout once stdin is closed, so a test passes
    only if the client half-closes the connection.
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, object]] = []
        self.inspections = 0
        self.hung_exec_closed = anyio.Event()

    async def handle(self, stream: SocketStream) -> None:
        async with stream:
            received = BufferedByteReceiveStream(stream)
            head = await received.receive_until(b"\r\n\r\n", 65536)
            request_line, *header_lines = head.decode().split("\r\n")
            method, path, _ = request_line.split(" ")
            headers = dict(line.split(": ", 1) for line in header_lines)
            length = int(headers.get("Content-Length", "0"))
            body = (
                json.loads(await received.receive_exactly(length)) if length else None
            )
            self.requests.append((method, path, body))
            await self._respond(stream, received, method, path, headers)

    async def _respond(
        self,
        stream: SocketStream,
        received: BufferedByteReceiveStream,
        method: str,
        path: str,
        headers: dict[str, str],
    ) -> None:
        if path.startswith("/v1.44/containers/json"):
            containers = [
                {
                    "Id": "second",
                    "Labels": {"com.docker.compose.container-number": "2"},
                },
                {"Id": "first", "Labels": {"com.docker.compose.container-number": "1"}},
            ]
            await stream.send(_chunked_response(200, containers))
        elif path == "/v1.44/containers/c1/exec":
            await stream.send(_response(201, {"Id": "e1"}))
        elif path == "/v1.44/containers/slow/exec":
            await stream.send(_response(201, {"Id": "hang"}))
        elif path == "/v1.44/exec/hang/start":
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
            # keep the exec running until the client closes the connection
            try:
                while True:
                    await stream.send(_frame(1, b""))
                    await anyio.sleep(0.01)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                self.hung_exec_closed.set()
        elif path == "/v1.44/containers/broken/exec":
            await stream.send(_response(201, {"Id": "syserr"}))
        elif path == "/v1.44/exec/syserr/start":
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
            await stream.send(_frame(1, b"partial") + _frame(3, b"daemon failure"))
        elif path == "/v1.44/containers/missing/exec":
            await stream.send(_response(404, {"message": "No such container: missing"}))
        elif path == "/v1.44/exec/e1/start":
            assert headers.get("Upgrade") == "tcp"
            await stream.send(
                b"HTTP/1.1 101 UPGRADED\r\n"
                b"Content-Type: application/vnd.docker.multiplexed-stream\r\n"
                b"Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n"
            )
            stdin = bytearray()
            while True:
                try:
                    stdin += await received.receive()
                except anyio.EndOfStream:
                    break
            # split a frame across sends to exercise the client's buffering
            output = _frame(1, bytes(stdin)) + _frame(2, b"err\n")
            await stream.send(output[:5])
            await stream.send(output[5:])
        elif path == "/v1.44/exec/e1/json":
            self.inspections += 1
            running = self.inspections < 3
            await stream.send(
                _response(
                    200,
                    {"Running": running, "ExitCode": None if running else 3, "Pid": 42},
                )
            )
        else:
            await stream.send(_response(500, {"message": f"unexpected {path}"}))


def _response(status: int, body: object) -> bytes:
    content = json.dumps(body).encode()
    return (
        f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(content)}\r\n\r\n"
    ).encode() + content


def _chunked_response(status: int, body: object) -> bytes:
    content = json.dumps(body).encode()
    middle = len(content) // 2
    chunks = b"".join(
        f"{len(part):x}\r\n".encode() + part + b"\r\n"
        for part in (content[:middle], content[middle:])
    )
    return (
        f"HTTP/1.1 {status} OK\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
        + chunks
        + b"0\r\n\r\n"
    )


@pytest.fixture
def fake_daemon_socket() -> Iterator[str]:
    # macOS limits Unix socket paths to 104 bytes, which pytest's tmp_path exceeds
    directory = tempfile.mkdtemp(prefix="eapi-", dir="/tmp")
    try:
        yield os.path.join(directory, "docker.sock")
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@contextlib.asynccontextmanager
async def _serving(socket_path: str) -> AsyncIterator[_FakeDaemon]:
    daemon = _FakeDaemon()
    listener = await anyio.create_unix_listener(socket_path)
    async with anyio.create_task_group() as tg:
        tg.start_soon(listener.serve, daemon.handle)
        try:
            yield daemon
        finally:
            tg.cancel_scope.cancel()
    await listener.aclose()


async def test_engine_api_exec_round_trip(fake_daemon_socket: str) -> None:
    async with _serving(fake_daemon_socket) as daemon:
        result = await exec_in_container(
            fake_daemon_socket,
            "c1",
            ["cat"],
            input=b"hello\n",
            env={"A": "1"},
            user="agent",
            workdir="/work",
            output_limit=1024,
        )
    assert result == EngineExecResult(
        returncode=3, stdout=b"hello\n", stderr=b"err\n", pid=42, exec_id="e1"
    )
    assert daemon.requests[0] == (
        "POST",
        "/v1.44/containers/c1/exec",
        {
            "AttachStdin": True,
            "AttachStdout": True,
            "AttachStderr": True,
            "Tty": False,
            "Cmd": ["cat"],
            "Env": ["A=1"],
            "User": "agent",
            "WorkingDir": "/work",
        },
    )
    assert daemon.requests[1] == (
        "POST",
        "/v1.44/exec/e1/start",
        {"Detach": False, "Tty": False},
    )
    assert daemon.inspections == 3


async def test_engine_api_exec_keeps_the_end_of_long_output(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket):
        result = await exec_in_container(
            fake_daemon_socket,
            "c1",
            ["cat"],
            input=b"a" * 100 + b"tail",
            env=None,
            user=None,
            workdir=None,
            output_limit=4,
        )
    assert result.stdout == b"tail"


async def test_engine_api_exec_raises_daemon_errors(fake_daemon_socket: str) -> None:
    async with _serving(fake_daemon_socket):
        with pytest.raises(EngineAPIError) as raised:
            await exec_in_container(
                fake_daemon_socket,
                "missing",
                ["true"],
                input=None,
                env=None,
                user=None,
                workdir=None,
                output_limit=4,
            )
    assert raised.value.status == 404
    assert raised.value.message == "No such container: missing"


async def test_engine_api_exec_raises_daemon_errors_in_the_stream(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket):
        with pytest.raises(EngineAPIError, match="daemon failure"):
            await exec_in_container(
                fake_daemon_socket,
                "broken",
                ["true"],
                input=None,
                env=None,
                user=None,
                workdir=None,
                output_limit=4,
            )


async def test_engine_api_find_container_picks_lowest_number(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket) as daemon:
        assert await find_container(fake_daemon_socket, "proj", "default") == "first"
    method, path, _ = daemon.requests[0]
    filters = json.loads(unquote(path.split("filters=", 1)[1]))
    assert filters == {
        "label": [
            "com.docker.compose.project=proj",
            "com.docker.compose.service=default",
            "com.docker.compose.oneoff=False",
        ],
        "status": ["running"],
    }


async def test_engine_api_unreachable_daemon(fake_daemon_socket: str) -> None:
    with pytest.raises(DaemonUnreachableError):
        await find_container(fake_daemon_socket, "proj", "default")


async def test_engine_api_exec_cancel_closes_the_connection(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket) as daemon:
        with anyio.move_on_after(0.5) as scope:
            await exec_in_container(
                fake_daemon_socket,
                "slow",
                ["sleep", "infinity"],
                input=None,
                env=None,
                user=None,
                workdir=None,
                output_limit=4,
            )
        assert scope.cancelled_caught
        with anyio.fail_after(5):
            await daemon.hung_exec_closed.wait()
