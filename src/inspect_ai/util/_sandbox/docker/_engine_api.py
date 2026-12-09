"""Docker Engine API client for running `exec` without the docker CLI.

Only `exec` uses the API. Compose lifecycle commands and file transfers stay
on the CLI, and both reach the same daemon because the endpoint comes from
`docker context inspect`.

Requests use a small HTTP/1.1 client on `anyio.connect_unix`, one connection
per request. Sending stdin's EOF to an exec requires half-closing the
connection, which httpx does not support.
"""

import json
import os
import socket
import struct
from logging import getLogger
from typing import Any, Callable, Literal, NamedTuple
from urllib.parse import quote

import anyio
from anyio.abc import SocketAttribute, SocketStream
from anyio.lowlevel import checkpoint_if_cancelled
from anyio.streams.buffered import BufferedByteReceiveStream

from inspect_ai.util._subprocess import CircularByteBuffer, subprocess

logger = getLogger(__name__)

_UNIX_SCHEME = "unix://"

# Docker 25 and later support this version; Docker 29 requires 1.44 or later.
API_VERSION = "v1.44"

_MAX_HEAD_BYTES = 64 * 1024
_RECEIVE_BYTES = 64 * 1024

# Polling for an exec's exit code after its output ends.
_EXIT_CODE_POLL_INTERVAL = 0.05
_EXIT_CODE_POLL_ATTEMPTS = 100

# Polling for an exec's PID after it starts. Docker sets `Pid` once the
# process has started, which is usually after the start request's response.
_PID_POLL_INTERVAL = 0.005
_PID_POLL_ATTEMPTS = 400

# Seconds an exec's streams may run after a cancellation shuts the connection
# down, before they are cancelled.
_SHUTDOWN_BACKSTOP = 2.0

# Header of a frame in the Engine API's multiplexed stream: stream type, three
# zero bytes, and the payload length as a big-endian uint32.
_FRAME_HEADER = struct.Struct(">BxxxI")
_STREAM_STDIN, _STREAM_STDOUT, _STREAM_STDERR, _STREAM_SYSTEMERR = 0, 1, 2, 3

# Results of `docker context inspect`, keyed by the environment variables the
# CLI reads to choose an endpoint.
_endpoints: dict[tuple[str | None, str | None], str | None] = {}


def docker_exec_mode() -> Literal["cli", "api"]:
    """Exec path selected by `INSPECT_DOCKER_EXEC`: `cli` (the default) or `api`.

    Raises:
        ValueError: The variable has another value.
    """
    value = os.environ.get("INSPECT_DOCKER_EXEC", "cli")
    if value == "cli":
        return "cli"
    if value == "api":
        return "api"
    raise ValueError(f"INSPECT_DOCKER_EXEC must be 'cli' or 'api', got {value!r}.")


async def docker_endpoint() -> str | None:
    """Socket path of the Docker daemon that the docker CLI would use.

    Runs `docker context inspect` once per combination of `DOCKER_HOST` and
    `DOCKER_CONTEXT`, so the CLI's own rules for choosing an endpoint apply.

    Returns:
        The path of the daemon's Unix socket, or `None` when the endpoint is not
        a Unix socket (TCP, TLS, SSH, a Windows named pipe) or cannot be
        determined. Callers use the CLI for exec in that case.
    """
    key = (os.environ.get("DOCKER_HOST"), os.environ.get("DOCKER_CONTEXT"))
    if key in _endpoints:
        return _endpoints[key]

    try:
        result = await subprocess(["docker", "context", "inspect"], timeout=30)
    except (FileNotFoundError, TimeoutError) as ex:
        endpoint, reason = None, f"docker context inspect failed: {ex!r}"
    else:
        if result.success:
            try:
                host = context_endpoint_host(result.stdout)
            except ValueError:
                endpoint = None
                reason = (
                    "docker context inspect printed output that is not JSON: "
                    f"{result.stdout[:200]!r}"
                )
            else:
                endpoint = unix_socket_path(host)
                reason = f"endpoint {host!r} is not a Unix socket"
        else:
            endpoint = None
            reason = f"docker context inspect failed: {result.stderr.strip()}"

    if key not in _endpoints:
        _endpoints[key] = endpoint
        if endpoint is None:
            logger.debug(f"Docker exec uses the CLI: {reason}")
    return _endpoints[key]


def context_endpoint_host(inspect_output: str) -> str | None:
    """Docker endpoint host from the JSON printed by `docker context inspect`.

    Args:
        inspect_output: Output of `docker context inspect` with no arguments: a
            JSON list containing the current context.

    Returns:
        The `Endpoints.docker.Host` value, or `None` when it is missing.

    Raises:
        ValueError: The output is not JSON.
    """
    contexts = json.loads(inspect_output)
    if not isinstance(contexts, list) or len(contexts) != 1:
        return None
    host: Any = contexts[0]
    for key in ("Endpoints", "docker", "Host"):
        if not isinstance(host, dict):
            return None
        host = host.get(key)
    return host if isinstance(host, str) and host else None


def unix_socket_path(host: str | None) -> str | None:
    """Socket path from a `unix://` Docker host, or `None` for any other host."""
    if host is None or not host.startswith(_UNIX_SCHEME):
        return None
    path = host.removeprefix(_UNIX_SCHEME)
    return path if path.startswith("/") else None


class EngineAPIError(Exception):
    """An error the Docker daemon reported.

    Either an HTTP error response with Docker's JSON `message`, or an error
    frame (stream type 3) in an exec's output.

    Attributes:
        message: The daemon's message, without Docker's "Error response from
            daemon" prefix.
        status: HTTP status of the response, or `None` for an error that
            arrived in an exec's output stream.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class EngineAPIProtocolError(RuntimeError):
    """A failure of a request that the Docker daemon did not report.

    The response was malformed or cut off, the connection was reset, or the
    daemon gave no exit code after the exec's output ended. For an exec,
    whether the command ran, and how it ended, is unknown.

    Attributes:
        problem: What failed.
        container_id: The exec's container, when known.
        exec_id: The exec's ID, when known.
    """

    def __init__(
        self,
        problem: str,
        *,
        container_id: str | None = None,
        exec_id: str | None = None,
    ) -> None:
        context = [
            f"{name} {value}"
            for name, value in (("container", container_id), ("exec", exec_id))
            if value
        ]
        super().__init__(
            f"Docker Engine API: {problem}"
            + (f" ({', '.join(context)})" if context else "")
        )
        self.problem = problem
        self.container_id = container_id
        self.exec_id = exec_id


class StreamFrame(NamedTuple):
    """One frame of an exec's output."""

    stream: Literal["stdout", "stderr"]
    payload: bytes


class Demultiplexed(NamedTuple):
    """Complete frames read from a buffer, and the bytes left after them."""

    frames: list[StreamFrame]
    remainder: bytes


def demultiplex(buffer: bytes) -> Demultiplexed:
    """Split the Engine API's multiplexed stdout/stderr stream into frames.

    Args:
        buffer: Bytes read from an attached exec with no TTY, starting at a frame
            header. Call again with the remainder and the next bytes read.

    Returns:
        The complete frames in `buffer` and the bytes of an incomplete frame.

    Raises:
        EngineAPIError: For a frame of the daemon's own errors (stream type 3).
        EngineAPIProtocolError: For an unknown stream type.
    """
    frames: list[StreamFrame] = []
    view = memoryview(buffer)
    offset = 0
    while len(view) - offset >= _FRAME_HEADER.size:
        stream, size = _FRAME_HEADER.unpack_from(view, offset)
        end = offset + _FRAME_HEADER.size + size
        if end > len(view):
            break
        payload = bytes(view[offset + _FRAME_HEADER.size : end])
        offset = end
        # Docker's stdcopy writes stdin frames to stdout
        if stream in (_STREAM_STDIN, _STREAM_STDOUT):
            frames.append(StreamFrame("stdout", payload))
        elif stream == _STREAM_STDERR:
            frames.append(StreamFrame("stderr", payload))
        elif stream == _STREAM_SYSTEMERR:
            raise EngineAPIError(payload.decode(errors="replace"))
        else:
            raise EngineAPIProtocolError(f"unknown stream type {stream} in exec output")
    return Demultiplexed(frames, bytes(view[offset:]))


class DaemonUnreachableError(Exception):
    """The Docker daemon's socket refused or failed the connection."""

    def __init__(self, socket_path: str) -> None:
        super().__init__(f"Cannot connect to the Docker daemon at unix://{socket_path}")
        self.socket_path = socket_path


class EngineExecResult(NamedTuple):
    """Result of an exec run through the Engine API."""

    returncode: int
    stdout: bytes
    """The last `output_limit` bytes of stdout."""
    stderr: bytes
    """The last `output_limit` bytes of stderr."""
    pid: int
    """Host PID of the exec's process, from `ExecInspect`; 0 if it never started."""
    exec_id: str


async def find_container(socket_path: str, project: str, service: str) -> str | None:
    """ID of the container of a Compose service that `docker compose exec` uses.

    Like `docker compose exec`, this lists the service's containers without
    `all`, so the daemon returns running containers, including paused and
    restarting ones, and leaves out stopped ones. An exec in a paused container
    then fails with the daemon's error, as on the CLI path.

    Args:
        socket_path: Path of the daemon's Unix socket.
        project: Compose project name.
        service: Compose service name.

    Returns:
        The ID of the listed container with the lowest container number (as
        `docker compose exec` without `--index` chooses), or `None` if none is
        listed.

    Raises:
        DaemonUnreachableError: The daemon's socket could not be reached.
        EngineAPIError: The daemon returned an error.
        EngineAPIProtocolError: The response was malformed or cut off.
    """
    filters = {
        "label": [
            f"com.docker.compose.project={project}",
            f"com.docker.compose.service={service}",
            "com.docker.compose.oneoff=False",
        ],
    }
    containers = await _request_json(
        socket_path, "GET", f"/containers/json?filters={quote(json.dumps(filters))}"
    )
    if not isinstance(containers, list) or not all(
        isinstance(c, dict) and isinstance(c.get("Id"), str) for c in containers
    ):
        raise EngineAPIProtocolError(
            f"malformed container list: {_excerpt(json.dumps(containers))}"
        )
    if not containers:
        return None

    def container_number(container: dict[str, Any]) -> int:
        labels = container.get("Labels")
        number = (
            labels.get("com.docker.compose.container-number")
            if isinstance(labels, dict)
            else None
        )
        return int(number) if isinstance(number, str) and number.isdigit() else 0

    return str(min(containers, key=container_number)["Id"])


async def exec_in_container(
    socket_path: str,
    container_id: str,
    cmd: list[str],
    *,
    input: bytes | None,
    env: dict[str, str] | None,
    user: str | None,
    workdir: str | None,
    output_limit: int,
    on_started: Callable[[int, str], None] | None = None,
) -> EngineExecResult:
    """Run a command in a container and wait for it to exit.

    The exec runs with stdin attached and no TTY, as `docker compose exec`
    runs it when its own stdin is not a terminal. Cancelling the call closes
    the connection; the daemon then stops relaying output but does not stop
    the process.

    Args:
        socket_path: Path of the daemon's Unix socket.
        container_id: Container to run the command in.
        cmd: Command and arguments.
        input: Bytes to write to the command's stdin before closing it.
        env: Environment variables to add to the container's.
        user: User (and optionally group) to run as; the container's default
            when `None`.
        workdir: Working directory; the container's default when `None`.
        output_limit: Bytes of stdout and of stderr to keep. Earlier output is
            discarded.
        on_started: Called with the host PID and exec ID once the process has
            started, while it runs. Not called if the exec ends before its PID
            is seen, or if inspecting it fails. Exceptions it raises are logged.

    Returns:
        The exit code, output, host PID and exec ID.

    Raises:
        DaemonUnreachableError: The daemon's socket could not be reached.
        EngineAPIError: The daemon returned an error.
        EngineAPIProtocolError: A response was malformed or cut off, or the
            daemon gave no exit code. Its message includes the container and,
            once created, the exec ID.
    """
    config: dict[str, Any] = {
        "AttachStdin": True,
        "AttachStdout": True,
        "AttachStderr": True,
        "Tty": False,
        "Cmd": cmd,
    }
    if env:
        config["Env"] = [f"{key}={value}" for key, value in env.items()]
    if user:
        config["User"] = user
    if workdir:
        config["WorkingDir"] = workdir
    exec_id: str | None = None
    try:
        created = await _request_json(
            socket_path, "POST", f"/containers/{container_id}/exec", config
        )
        if not isinstance(created, dict) or not isinstance(created.get("Id"), str):
            raise EngineAPIProtocolError(
                f"malformed exec create response: {_excerpt(json.dumps(created))}"
            )
        exec_id = created["Id"]
        output = await _attach(socket_path, exec_id, input, output_limit, on_started)
        returncode, pid = await _exit_status(
            socket_path, exec_id, connection_reset=output.connection_reset
        )
    except EngineAPIProtocolError as ex:
        raise EngineAPIProtocolError(
            ex.problem, container_id=container_id, exec_id=exec_id
        ) from ex
    return EngineExecResult(
        returncode=returncode,
        stdout=output.stdout,
        stderr=output.stderr,
        pid=pid,
        exec_id=exec_id,
    )


class _Output(NamedTuple):
    stdout: bytes
    stderr: bytes
    connection_reset: bool


async def _attach(
    socket_path: str,
    exec_id: str,
    input: bytes | None,
    output_limit: int,
    on_started: Callable[[int, str], None] | None,
) -> _Output:
    """Start an exec, write its stdin, and read its output until it ends.

    The output can end with a connection reset rather than EOF: on Linux, a
    read fails with ECONNRESET if the peer closed a Unix socket with data
    still unread, such as stdin the command did not read.
    """
    stdout = CircularByteBuffer(output_limit)
    stderr = CircularByteBuffer(output_limit)
    async with await _connect(socket_path) as connection:
        await _send(
            connection,
            _request_bytes(
                "POST",
                f"/exec/{exec_id}/start",
                {"Detach": False, "Tty": False},
                upgrade=True,
            ),
        )
        received = BufferedByteReceiveStream(connection)
        status, headers = await _receive_head(received)
        if status not in (101, 200):
            raise _response_error(status, await _receive_body(received, headers))

        async def write_stdin() -> None:
            try:
                if input:
                    await connection.send(input)
                await connection.send_eof()
            except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError):
                # The command exited or closed stdin before reading all of it;
                # its exit code and output report what happened.
                pass

        connection_reset = False

        async def read_output() -> None:
            nonlocal connection_reset
            pending = b""
            while True:
                try:
                    chunk = await received.receive(_RECEIVE_BYTES)
                except anyio.EndOfStream:
                    break
                except anyio.BrokenResourceError:
                    connection_reset = True
                    break
                frames, pending = demultiplex(pending + chunk)
                for frame in frames:
                    (stdout if frame.stream == "stdout" else stderr).write(
                        frame.payload
                    )
            if pending:
                raise EngineAPIProtocolError("output ended inside a frame")

        # Shielded so that a cancellation from outside shuts the socket down
        # rather than cancelling a task that waits on it.
        streaming_scope = anyio.CancelScope(shield=True)

        async def shut_down_on_cancel() -> None:
            try:
                await anyio.sleep_forever()
            finally:
                _shut_down(connection)
                # in case the shutdown does not wake the reader or the writer
                streaming_scope.deadline = anyio.current_time() + _SHUTDOWN_BACKSTOP

        # Raised after the task group exits, so it is not wrapped in an
        # exception group.
        output_error: EngineAPIError | EngineAPIProtocolError | None = None
        async with anyio.create_task_group() as watcher:
            watcher.start_soon(shut_down_on_cancel)
            if on_started is not None:
                # Outside the shielded scope, so it stops when the output ends.
                watcher.start_soon(_report_pid, socket_path, exec_id, on_started)
            with streaming_scope:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(write_stdin)
                    try:
                        await read_output()
                    except (EngineAPIError, EngineAPIProtocolError) as ex:
                        output_error = ex
                    finally:
                        _shut_down(connection)
            watcher.cancel_scope.cancel()
    # A cancellation from outside takes precedence over the output's error.
    await checkpoint_if_cancelled()
    if output_error is not None:
        raise output_error
    return _Output(stdout.getvalue(), stderr.getvalue(), connection_reset)


async def _report_pid(
    socket_path: str, exec_id: str, on_started: Callable[[int, str], None]
) -> None:
    """Call `on_started` with the exec's PID once `ExecInspect` reports it."""
    for _ in range(_PID_POLL_ATTEMPTS):
        try:
            info = await _request_json(socket_path, "GET", f"/exec/{exec_id}/json")
        except (EngineAPIError, EngineAPIProtocolError, DaemonUnreachableError) as ex:
            logger.debug(f"Inspecting exec {exec_id} for its PID failed: {ex}")
            return
        if not isinstance(info, dict):
            return
        pid = info.get("Pid")
        if isinstance(pid, int) and pid > 0:
            try:
                on_started(pid, exec_id)
            except Exception as ex:
                logger.warning(f"Reporting the PID of exec {exec_id} failed: {ex!r}")
            return
        if info.get("ExitCode") is not None:
            return
        await anyio.sleep(_PID_POLL_INTERVAL)


def _shut_down(connection: SocketStream) -> None:
    """End a receive or stdin write that is waiting on the connection.

    A waiting send fails with `EPIPE`, and a waiting receive ends. Cancelling
    either instead can make asyncio log `InvalidStateError`, when anyio's
    readiness callback is already queued for the cancelled future.
    """
    raw_socket = connection.extra(SocketAttribute.raw_socket)
    # Separate calls: macOS refuses `SHUT_RDWR`, and `SHUT_RD`, with ENOTCONN
    # once the daemon has ended the output. Linux wakes the writer only when
    # both directions are shut down.
    for how in (socket.SHUT_WR, socket.SHUT_RD):
        try:
            raw_socket.shutdown(how)
        except OSError:
            pass


class _ExitStatus(NamedTuple):
    returncode: int
    pid: int


async def _exit_status(
    socket_path: str, exec_id: str, *, connection_reset: bool
) -> _ExitStatus:
    """Exit code and PID of an exec whose output has ended.

    The output can end before the daemon records the exit code, so this polls.
    An exec that has not exited by the end of the polling raises: if the
    connection was reset, its output may also be incomplete.
    """
    for _ in range(_EXIT_CODE_POLL_ATTEMPTS):
        info = await _request_json(socket_path, "GET", f"/exec/{exec_id}/json")
        if not isinstance(info, dict):
            raise EngineAPIProtocolError(
                f"malformed exec inspect response: {_excerpt(json.dumps(info))}"
            )
        exit_code = info.get("ExitCode")
        if not info.get("Running") and isinstance(exit_code, int):
            pid = info.get("Pid")
            return _ExitStatus(exit_code, pid if isinstance(pid, int) else 0)
        await anyio.sleep(_EXIT_CODE_POLL_INTERVAL)
    wait = f"{_EXIT_CODE_POLL_INTERVAL * _EXIT_CODE_POLL_ATTEMPTS:g} seconds"
    raise EngineAPIProtocolError(
        f"connection reset, and the exec had not exited {wait} later"
        if connection_reset
        else f"no exit code {wait} after the output ended"
    )


class _Head(NamedTuple):
    status: int
    headers: dict[str, str]


async def _connect(socket_path: str) -> SocketStream:
    try:
        return await anyio.connect_unix(socket_path)
    except OSError as ex:
        raise DaemonUnreachableError(socket_path) from ex


def _request_bytes(
    method: str, path: str, body: object | None, *, upgrade: bool = False
) -> bytes:
    payload = json.dumps(body).encode() if body is not None else b""
    lines = [
        f"{method} /{API_VERSION}{path} HTTP/1.1",
        "Host: docker",
        f"Content-Length: {len(payload)}",
    ]
    if body is not None:
        lines.append("Content-Type: application/json")
    if upgrade:
        lines += ["Connection: Upgrade", "Upgrade: tcp"]
    else:
        lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + payload


async def _send(connection: SocketStream, data: bytes) -> None:
    try:
        await connection.send(data)
    except anyio.BrokenResourceError as ex:
        raise EngineAPIProtocolError("connection reset while sending a request") from ex


async def _request_json(
    socket_path: str, method: str, path: str, body: object | None = None
) -> Any:
    async with await _connect(socket_path) as connection:
        await _send(connection, _request_bytes(method, path, body))
        received = BufferedByteReceiveStream(connection)
        status, headers = await _receive_head(received)
        content = await _receive_body(received, headers)
    if status >= 400:
        raise _response_error(status, content)
    try:
        return json.loads(content) if content else None
    except ValueError as ex:
        raise EngineAPIProtocolError(
            f"malformed response to {method} {path}: {_excerpt(content)}"
        ) from ex


def _response_error(status: int, content: bytes) -> Exception:
    """The daemon's error for an HTTP error response, if it has Docker's form."""
    try:
        message = json.loads(content).get("message")
    except (ValueError, AttributeError):
        message = None
    if isinstance(message, str):
        return EngineAPIError(message, status)
    return EngineAPIProtocolError(
        f"HTTP {status} response without an error message: {_excerpt(content)}"
    )


def _excerpt(content: str | bytes) -> str:
    return repr(content[:200])


async def _receive_head(received: BufferedByteReceiveStream) -> _Head:
    try:
        head = await received.receive_until(b"\r\n\r\n", _MAX_HEAD_BYTES)
    except (anyio.IncompleteRead, anyio.DelimiterNotFound) as ex:
        raise EngineAPIProtocolError("malformed or missing response head") from ex
    except anyio.BrokenResourceError as ex:
        raise EngineAPIProtocolError("connection reset before the response") from ex
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    parts = status_line.split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        raise EngineAPIProtocolError(f"malformed status line: {status_line!r}")
    headers: dict[str, str] = {}
    for line in header_lines:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return _Head(int(parts[1]), headers)


async def _receive_body(
    received: BufferedByteReceiveStream, headers: dict[str, str]
) -> bytes:
    try:
        if headers.get("transfer-encoding", "").lower() == "chunked":
            chunks: list[bytes] = []
            while True:
                size_line = await received.receive_until(b"\r\n", _MAX_HEAD_BYTES)
                size = int(size_line.split(b";", 1)[0], 16)
                if size == 0:
                    return b"".join(chunks)
                chunks.append(await received.receive_exactly(size))
                await received.receive_exactly(2)
        if "content-length" in headers:
            return await received.receive_exactly(int(headers["content-length"]))
        content: list[bytes] = []
        while True:
            try:
                content.append(await received.receive(_RECEIVE_BYTES))
            except anyio.EndOfStream:
                return b"".join(content)
    except (anyio.IncompleteRead, anyio.DelimiterNotFound, ValueError) as ex:
        raise EngineAPIProtocolError("malformed response body") from ex
    except anyio.BrokenResourceError as ex:
        raise EngineAPIProtocolError("connection reset inside the response") from ex
