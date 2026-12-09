import asyncio
import contextlib
import json
import os
import shutil
import struct
import tempfile
from collections.abc import AsyncIterator, Iterator
from urllib.parse import parse_qs, urlsplit

import anyio
import pytest
from anyio.abc import SocketStream
from anyio.streams.buffered import BufferedByteReceiveStream

from inspect_ai.util import ExecResult, SandboxTimeoutError
from inspect_ai.util._sandbox.docker import _engine_api
from inspect_ai.util._sandbox.docker import docker as docker_module
from inspect_ai.util._sandbox.docker._engine_api import (
    DaemonUnreachableError,
    Demultiplexed,
    EngineAPIError,
    EngineAPIProtocolError,
    EngineExecResult,
    StreamFrame,
    context_endpoint_host,
    demultiplex,
    docker_endpoint,
    exec_in_container,
    find_container,
    unix_socket_path,
)
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.docker.util import ComposeProject
from inspect_ai.util._sandbox.environment import (
    SandboxUnavailableError,
    SandboxUserUnsupportedError,
)
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._sandbox.limits import SandboxEnvironmentLimits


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


def test_engine_api_context_endpoint_host_rejects_non_json() -> None:
    with pytest.raises(ValueError):
        context_endpoint_host("not json")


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
        ExecResult(
            success=True,
            returncode=0,
            stdout="WARNING: something unexpected\n[]",
            stderr="",
        ),
    ],
    ids=["ssh", "unknown-context", "not-json"],
)
async def test_engine_api_endpoint_falls_back_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, result: ExecResult[str]
) -> None:
    calls = 0

    async def fake_subprocess(*args: object, **kwargs: object) -> ExecResult[str]:
        nonlocal calls
        calls += 1
        return result

    messages: list[str] = []
    monkeypatch.setattr(_engine_api, "subprocess", fake_subprocess)
    monkeypatch.setattr(
        _engine_api.logger, "debug", lambda msg, *a, **k: messages.append(str(msg))
    )
    assert await docker_endpoint() is None
    assert await docker_endpoint() is None
    assert len(messages) == 1
    assert calls == 1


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
    with pytest.raises(EngineAPIProtocolError, match="unknown stream type 7"):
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
        self.pid_reported = anyio.Event()
        self.started_inspections = 0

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
        if path.startswith("/v1.44/containers/json") and "project%3Dempty" in path:
            await stream.send(_response(200, []))
        elif path.startswith("/v1.44/containers/json"):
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
        elif path == "/v1.44/containers/c2/exec":
            await stream.send(_response(201, {"Id": "e2"}))
        elif path == "/v1.44/exec/e2/start":
            # The output ends only after the client has reported the PID.
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
            await self.pid_reported.wait()
            await stream.send(_frame(1, b"done"))
        elif path == "/v1.44/exec/e2/json":
            self.started_inspections += 1
            # The first inspection comes before the process has started.
            pid = 55 if self.started_inspections > 1 else 0
            running = not self.pid_reported.is_set()
            await stream.send(
                _response(
                    200,
                    {
                        "Running": running,
                        "ExitCode": None if running else 0,
                        "Pid": pid,
                    },
                )
            )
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
        elif path == "/v1.44/exec/chatty/start":
            # output never stops, and stdin is never read
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
            with contextlib.suppress(anyio.BrokenResourceError, OSError):
                while True:
                    await stream.send(_frame(1, b"."))
                    await anyio.sleep(0)
        elif path == "/v1.44/exec/sipping/start":
            # stdin is read slowly, and there is no output
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
            with contextlib.suppress(anyio.EndOfStream, anyio.BrokenResourceError):
                while True:
                    await received.receive(4096)
                    await anyio.sleep(0)
        elif path == "/v1.44/exec/syserr/start":
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n")
            await stream.send(_frame(1, b"partial") + _frame(3, b"daemon failure"))
        elif path in (
            f"/v1.44/containers/{name}/exec"
            for name in (
                "unread",
                "idle",
                "truncated",
                "badstream",
                "running",
                "chatty",
                "sipping",
            )
        ):
            await stream.send(_response(201, {"Id": path.split("/")[3]}))
        elif path == "/v1.44/containers/badcreate/exec":
            await stream.send(_response(201, {"Warnings": []}))
        elif path == "/v1.44/containers/texterror/exec":
            await stream.send(
                b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n"
                b"Content-Length: 11\r\n\r\nbad gateway"
            )
        elif path == "/v1.44/exec/truncated/start":
            await stream.send(
                b"HTTP/1.1 101 UPGRADED\r\n\r\n" + _frame(1, b"partial")[:10]
            )
        elif path == "/v1.44/exec/badstream/start":
            # the connection stays open, with stdin unread
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n" + _frame(7, b"?"))
            await anyio.sleep_forever()
        elif path == "/v1.44/exec/running/start":
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n" + _frame(1, b"out"))
        elif path == "/v1.44/exec/running/json":
            await stream.send(
                _response(200, {"Running": True, "ExitCode": None, "Pid": 7})
            )
        elif path == "/v1.44/exec/unread/start":
            # The command exits without reading stdin. This order makes the
            # client's socket writable just after it reads the end of the output,
            # while its stdin write is still waiting.
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n" + _frame(1, b"done"))
            for _ in range(5):
                await anyio.sleep(0)
            await stream.send_eof()
            with contextlib.suppress(anyio.EndOfStream, anyio.BrokenResourceError):
                await stream.receive()
        elif path == "/v1.44/exec/idle/start":
            # the output ends, but the connection stays open and stdin unread
            await stream.send(b"HTTP/1.1 101 UPGRADED\r\n\r\n" + _frame(1, b"done"))
            await stream.send_eof()
            await anyio.sleep_forever()
        elif path in ("/v1.44/exec/unread/json", "/v1.44/exec/idle/json"):
            await stream.send(
                _response(200, {"Running": False, "ExitCode": 0, "Pid": 7})
            )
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


async def test_engine_api_exec_reports_the_pid_while_running(
    fake_daemon_socket: str,
) -> None:
    started: list[tuple[int, str]] = []
    async with _serving(fake_daemon_socket) as daemon:

        def on_started(pid: int, exec_id: str) -> None:
            started.append((pid, exec_id))
            daemon.pid_reported.set()

        with anyio.fail_after(5):
            result = await exec_in_container(
                fake_daemon_socket,
                "c2",
                ["true"],
                input=None,
                env=None,
                user=None,
                workdir=None,
                output_limit=1024,
                on_started=on_started,
            )
    assert started == [(55, "e2")]
    assert (result.pid, result.stdout) == (55, b"done")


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


async def test_engine_api_exec_unread_stdin_raises_no_callback_errors(
    fake_daemon_socket: str,
) -> None:
    # anyio's test runner fails the test if an asyncio callback raises, such as
    # an InvalidStateError from a cancelled wait for the socket to be writable.
    async with _serving(fake_daemon_socket):
        for _ in range(20):
            result = await exec_in_container(
                fake_daemon_socket,
                "unread",
                ["true"],
                input=b"x" * (8 << 20),
                env=None,
                user=None,
                workdir=None,
                output_limit=1024,
            )
            assert result.stdout == b"done"


async def test_engine_api_exec_ends_when_stdin_is_never_read(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket):
        with anyio.fail_after(10):
            result = await exec_in_container(
                fake_daemon_socket,
                "idle",
                ["true"],
                input=b"x" * (8 << 20),
                env=None,
                user=None,
                workdir=None,
                output_limit=1024,
            )
    assert result.stdout == b"done"


async def _exec(socket_path: str, container_id: str, input: bytes | None) -> None:
    await exec_in_container(
        socket_path,
        container_id,
        ["true"],
        input=input,
        env=None,
        user=None,
        workdir=None,
        output_limit=1024,
    )


@pytest.mark.parametrize(
    "container,exec_id,problem",
    [
        ("truncated", "truncated", "output ended inside a frame"),
        ("badstream", "badstream", "unknown stream type 7 in exec output"),
        ("badcreate", None, "malformed exec create response: '{\"Warnings\": []}'"),
        (
            "texterror",
            None,
            "HTTP 502 response without an error message: b'bad gateway'",
        ),
    ],
)
async def test_engine_api_exec_raises_for_failures_the_daemon_did_not_report(
    fake_daemon_socket: str, container: str, exec_id: str | None, problem: str
) -> None:
    async with _serving(fake_daemon_socket):
        with anyio.fail_after(10), pytest.raises(EngineAPIProtocolError) as raised:
            await _exec(fake_daemon_socket, container, b"x" * (8 << 20))
    assert raised.value.problem == problem
    assert raised.value.container_id == container
    assert raised.value.exec_id == exec_id
    assert container in str(raised.value)


async def test_engine_api_exec_raises_without_an_exit_code(
    fake_daemon_socket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_engine_api, "_EXIT_CODE_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(_engine_api, "_EXIT_CODE_POLL_ATTEMPTS", 3)
    async with _serving(fake_daemon_socket):
        with pytest.raises(EngineAPIProtocolError) as raised:
            await _exec(fake_daemon_socket, "running", None)
    assert raised.value.problem == "no exit code 0.003 seconds after the output ended"
    assert raised.value.exec_id == "running"


class _ResetAtEnd(BufferedByteReceiveStream):
    """Ends the stream with a connection reset, as Linux does for unread stdin."""

    async def receive(self, max_bytes: int = 65536) -> bytes:
        try:
            return await super().receive(max_bytes)
        except anyio.EndOfStream as ex:
            raise anyio.BrokenResourceError() from ex


async def test_engine_api_exec_accepts_a_reset_from_an_exited_command(
    fake_daemon_socket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_engine_api, "BufferedByteReceiveStream", _ResetAtEnd)
    async with _serving(fake_daemon_socket):
        result = await exec_in_container(
            fake_daemon_socket,
            "c1",
            ["cat"],
            input=b"hello\n",
            env=None,
            user=None,
            workdir=None,
            output_limit=1024,
        )
    assert (result.returncode, result.stdout) == (3, b"hello\n")


async def test_engine_api_exec_raises_for_a_reset_while_running(
    fake_daemon_socket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_engine_api, "BufferedByteReceiveStream", _ResetAtEnd)
    monkeypatch.setattr(_engine_api, "_EXIT_CODE_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(_engine_api, "_EXIT_CODE_POLL_ATTEMPTS", 3)
    async with _serving(fake_daemon_socket):
        with pytest.raises(EngineAPIProtocolError) as raised:
            await _exec(fake_daemon_socket, "running", None)
    assert raised.value.problem == (
        "connection reset, and the exec had not exited 0.003 seconds later"
    )


async def test_engine_api_find_container_picks_lowest_number(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket) as daemon:
        assert await find_container(fake_daemon_socket, "proj", "default") == "first"
    method, path, _ = daemon.requests[0]
    # Without `all` or a status filter, the daemon lists running, paused and
    # restarting containers, as for `docker compose exec`.
    query = parse_qs(urlsplit(path).query)
    assert query.keys() == {"filters"}
    assert json.loads(query["filters"][0]) == {
        "label": [
            "com.docker.compose.project=proj",
            "com.docker.compose.service=default",
            "com.docker.compose.oneoff=False",
        ]
    }


async def test_engine_api_find_container_without_containers(
    fake_daemon_socket: str,
) -> None:
    async with _serving(fake_daemon_socket):
        assert await find_container(fake_daemon_socket, "empty", "default") is None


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


@contextlib.contextmanager
def _asyncio_callback_errors() -> Iterator[list[str]]:
    """Messages of the errors asyncio would log from callbacks; none on trio."""
    errors: list[str] = []
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        yield errors
        return
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
    try:
        yield errors
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize("container", ["chatty", "sipping"])
async def test_engine_api_exec_cancelled_by_another_task_logs_no_errors(
    fake_daemon_socket: str, container: str
) -> None:
    # On asyncio, a task that cancels the exec runs before the readiness
    # callbacks of the same loop iteration, so the race needs a socket that is
    # ready as the exec is cancelled. A timer's cancellation runs after them.
    async with _serving(fake_daemon_socket):
        with _asyncio_callback_errors() as errors:
            for attempt in range(20):
                async with anyio.create_task_group() as tg:

                    async def cancel_later(delay: float) -> None:
                        await anyio.sleep(delay)
                        tg.cancel_scope.cancel()

                    tg.start_soon(cancel_later, 0.02 + attempt % 5 * 0.003)
                    await _exec(fake_daemon_socket, container, b"x" * (16 << 20))
                assert tg.cancel_scope.cancelled_caught
    assert errors == []


@pytest.mark.parametrize("shutdown_wakes", [True, False])
async def test_engine_api_exec_cancel_during_a_blocked_write_is_prompt(
    fake_daemon_socket: str, monkeypatch: pytest.MonkeyPatch, shutdown_wakes: bool
) -> None:
    if not shutdown_wakes:
        monkeypatch.setattr(_engine_api, "_shut_down", lambda connection: None)
        monkeypatch.setattr(_engine_api, "_SHUTDOWN_BACKSTOP", 0.2)
    async with _serving(fake_daemon_socket) as daemon:
        start = anyio.current_time()
        with pytest.raises(TimeoutError), anyio.fail_after(0.3):
            await _exec(fake_daemon_socket, "slow", b"x" * (16 << 20))
        assert anyio.current_time() - start < 2
        with anyio.fail_after(5):
            await daemon.hung_exec_closed.wait()


# --- DockerSandboxEnvironment.exec on the API path, without a daemon ---------


def _sandbox() -> DockerSandboxEnvironment:
    return DockerSandboxEnvironment(
        service="default",
        project=ComposeProject(
            name="proj", config=None, sample_id=1, epoch=1, env=None
        ),
        working_dir="/work",
    )


class _FakeEngine:
    """Stands in for the Engine API client functions the docker module calls."""

    def __init__(
        self,
        result: EngineExecResult | Exception,
        container: str | None = "c1",
    ) -> None:
        self.result = result
        self.container = container
        self.lookups = 0
        self.execs: list[dict[str, object]] = []

    async def find_container(
        self, socket_path: str, project: str, service: str
    ) -> str | None:
        self.lookups += 1
        return self.container

    async def exec_in_container(
        self, socket_path: str, container_id: str, cmd: list[str], **kwargs: object
    ) -> EngineExecResult:
        self.execs.append({"container_id": container_id, "cmd": cmd, **kwargs})
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def api_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    async def endpoint() -> str:
        return "/fake/docker.sock"

    async def no_cli(*args: object, **kwargs: object) -> ExecResult[str]:
        raise AssertionError("the CLI path must not be used")

    monkeypatch.setenv("INSPECT_DOCKER_EXEC", "api")
    monkeypatch.setattr(docker_module, "docker_endpoint", endpoint)
    monkeypatch.setattr(docker_module, "compose_exec", no_cli)


def _install(monkeypatch: pytest.MonkeyPatch, engine: _FakeEngine) -> None:
    monkeypatch.setattr(docker_module, "find_container", engine.find_container)
    monkeypatch.setattr(docker_module, "exec_in_container", engine.exec_in_container)


OK_RESULT = EngineExecResult(
    returncode=0, stdout=b"out\n", stderr=b"", pid=1234, exec_id="e1"
)


@pytest.mark.usefixtures("api_exec")
async def test_engine_api_exec_passes_the_cli_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _FakeEngine(OK_RESULT)
    _install(monkeypatch, engine)
    sandbox = _sandbox()
    result = await sandbox.exec(
        ["echo", "hi"], input="in", cwd="sub", env={"A": "1"}, user="u", timeout=7
    )
    assert result == ExecResult(success=True, returncode=0, stdout="out\n", stderr="")
    await sandbox.exec(["true"])
    assert engine.lookups == 1
    assert engine.execs[0] == {
        "container_id": "c1",
        "cmd": ["/usr/bin/timeout", "-k", "5s", "7s", "echo", "hi"],
        "input": b"in",
        "env": {"A": "1"},
        "user": "u",
        "workdir": "/work/sub",
        "output_limit": SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
        # Without agent telemetry, the exec isn't inspected for its PID.
        "on_started": None,
    }
    assert engine.execs[1]["cmd"] == ["true"]


@pytest.mark.usefixtures("api_exec")
@pytest.mark.parametrize(
    "error,stderr",
    [
        (
            EngineAPIError(
                "unable to find user nobody-here: no matching entries in passwd file",
                400,
            ),
            "Error response from daemon: unable to find user nobody-here: "
            "no matching entries in passwd file\n",
        ),
        (
            EngineAPIError(
                "Container 0123abcd is paused, unpause the container before exec",
                409,
            ),
            "Error response from daemon: Container 0123abcd is paused, "
            "unpause the container before exec\n",
        ),
        (
            DaemonUnreachableError("/fake/docker.sock"),
            "Cannot connect to the Docker daemon at unix:///fake/docker.sock. "
            "Is the docker daemon running?\n",
        ),
    ],
    ids=["daemon-error", "paused", "unreachable"],
)
async def test_engine_api_exec_reports_errors_as_the_cli_does(
    monkeypatch: pytest.MonkeyPatch, error: Exception, stderr: str
) -> None:
    _install(monkeypatch, _FakeEngine(error))
    assert await _sandbox().exec(["whoami"], user="nobody-here") == ExecResult(
        success=False, returncode=1, stdout="", stderr=stderr
    )


@pytest.mark.usefixtures("api_exec")
async def test_engine_api_exec_reports_an_error_frame_as_the_cli_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _FakeEngine(EngineAPIError("exec failed")))
    assert await _sandbox().exec(["true"]) == ExecResult(
        success=False,
        returncode=1,
        stdout="",
        stderr="error from daemon in stream: exec failed\n",
    )


@pytest.mark.usefixtures("api_exec")
async def test_engine_api_exec_raises_failures_the_daemon_did_not_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = EngineAPIProtocolError(
        "output ended inside a frame", container_id="c1", exec_id="e1"
    )
    _install(monkeypatch, _FakeEngine(error))
    with pytest.raises(EngineAPIProtocolError) as raised:
        await SandboxEnvironmentProxy(_sandbox()).exec(["true"])
    assert raised.value is error


@pytest.mark.usefixtures("api_exec")
async def test_engine_api_unknown_user_reaches_write_file_as_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = EngineAPIError(
        "unable to find user nobody-here: no matching entries in passwd file", 400
    )
    _install(monkeypatch, _FakeEngine(error))
    with pytest.raises(SandboxUserUnsupportedError):
        await _sandbox().write_file("/tmp/x", "data", user="nobody-here")


@pytest.mark.usefixtures("api_exec")
@pytest.mark.parametrize(
    "result,container",
    [
        (OK_RESULT, None),
        (EngineAPIError("No such container: c1", 404), "c1"),
        (EngineAPIError("container c1 is not running", 409), "c1"),
    ],
    ids=["no-container", "removed", "stopped"],
)
async def test_engine_api_exec_without_a_running_container_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    result: EngineExecResult | Exception,
    container: str | None,
    diagnostics: list[str],
) -> None:
    engine = _FakeEngine(result, container=container)
    _install(monkeypatch, engine)
    sandbox = _sandbox()
    for _ in range(2):
        with pytest.raises(
            SandboxUnavailableError, match='service "default" is not running'
        ):
            await sandbox.exec(["true"])
    # the container is looked up again after a failure
    assert engine.lookups == 2
    assert diagnostics == ["logged"]


class _RecreatedEngine(_FakeEngine):
    """The service's container is replaced after the first exec."""

    def __init__(self, replacement: str | None) -> None:
        super().__init__(OK_RESULT, container="old")
        self.replacement = replacement
        self.removed = False

    async def find_container(
        self, socket_path: str, project: str, service: str
    ) -> str | None:
        self.lookups += 1
        return self.replacement if self.removed else self.container

    async def exec_in_container(
        self, socket_path: str, container_id: str, cmd: list[str], **kwargs: object
    ) -> EngineExecResult:
        self.execs.append({"container_id": container_id})
        if container_id == "old" and self.removed:
            raise EngineAPIError("No such container: old", 404)
        return OK_RESULT


@pytest.fixture
def diagnostics(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    logged: list[str] = []

    async def fake_diagnostics(*args: object, **kwargs: object) -> str:
        logged.append("logged")
        return "diagnostics"

    monkeypatch.setattr(
        docker_module, "sandbox_unavailable_diagnostics", fake_diagnostics
    )
    return logged


@pytest.mark.usefixtures("api_exec")
async def test_engine_api_exec_follows_a_recreated_container(
    monkeypatch: pytest.MonkeyPatch, diagnostics: list[str]
) -> None:
    engine = _RecreatedEngine(replacement="new")
    _install(monkeypatch, engine)
    sandbox = _sandbox()
    await sandbox.exec(["true"])
    engine.removed = True
    for _ in range(2):
        assert (await sandbox.exec(["true"])).success
    assert [e["container_id"] for e in engine.execs] == ["old", "old", "new", "new"]
    assert engine.lookups == 2
    assert diagnostics == []
    assert not sandbox._unavailable_diagnostics_logged


@pytest.mark.usefixtures("api_exec")
async def test_engine_api_exec_with_a_removed_container_and_no_replacement(
    monkeypatch: pytest.MonkeyPatch, diagnostics: list[str]
) -> None:
    engine = _RecreatedEngine(replacement=None)
    _install(monkeypatch, engine)
    sandbox = _sandbox()
    await sandbox.exec(["true"])
    engine.removed = True
    with pytest.raises(SandboxUnavailableError, match='service "default"'):
        await sandbox.exec(["true"])
    assert engine.lookups == 2
    assert diagnostics == ["logged"]


@pytest.mark.usefixtures("api_exec")
@pytest.mark.parametrize("retry", [False, True])
async def test_engine_api_host_timeout_is_no_response(
    monkeypatch: pytest.MonkeyPatch, retry: bool
) -> None:
    timeouts: list[float | None] = []

    class HangingEngine(_FakeEngine):
        async def exec_in_container(
            self, socket_path: str, container_id: str, cmd: list[str], **kwargs: object
        ) -> EngineExecResult:
            timeouts.append(anyio.current_effective_deadline() - anyio.current_time())
            raise TimeoutError()

    _install(monkeypatch, HangingEngine(OK_RESULT))
    with pytest.raises(SandboxTimeoutError) as raised:
        await SandboxEnvironmentProxy(_sandbox()).exec(
            ["sleep", "300"], timeout=30, timeout_retry=retry
        )
    assert raised.value.reason == "no_response"
    assert "Docker exec" in str(raised.value)
    assert [round(t) for t in timeouts if t is not None] == (
        [40, 40, 20] if retry else [40]
    )


async def test_engine_api_falls_back_to_the_cli_without_a_unix_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_endpoint() -> None:
        return None

    async def fake_compose_exec(*args: object, **kwargs: object) -> ExecResult[str]:
        return ExecResult(success=True, returncode=0, stdout="cli", stderr="")

    monkeypatch.setenv("INSPECT_DOCKER_EXEC", "api")
    monkeypatch.setattr(docker_module, "docker_endpoint", no_endpoint)
    monkeypatch.setattr(docker_module, "compose_exec", fake_compose_exec)
    assert (await _sandbox().exec(["true"])).stdout == "cli"


@pytest.mark.parametrize("value", ["API", "engine", ""])
async def test_engine_api_rejects_unknown_exec_mode(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("INSPECT_DOCKER_EXEC", value)
    with pytest.raises(ValueError, match="INSPECT_DOCKER_EXEC"):
        await _sandbox().exec(["true"])
