"""Docker Engine API client for running `exec` without the docker CLI.

Only `exec` uses the API. Compose lifecycle commands and file transfers stay
on the CLI, and both talk to the same daemon because the endpoint comes from
`docker context inspect`.
"""

import json
import os
import struct
from logging import getLogger
from typing import Any, Literal, NamedTuple

from inspect_ai.util._subprocess import subprocess

logger = getLogger(__name__)

_UNIX_SCHEME = "unix://"

# Header of a frame in the Engine API's multiplexed stream: stream type, three
# zero bytes, and the payload length as a big-endian uint32.
_FRAME_HEADER = struct.Struct(">BxxxI")
_STREAM_STDIN, _STREAM_STDOUT, _STREAM_STDERR, _STREAM_SYSTEMERR = 0, 1, 2, 3

# Results of `docker context inspect`, keyed by the environment variables the
# CLI reads to choose an endpoint.
_endpoints: dict[tuple[str | None, str | None], str | None] = {}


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
            host = context_endpoint_host(result.stdout)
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
    """An error reported by the Docker daemon, or a malformed response from it.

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
        EngineAPIError: For a frame of the daemon's own errors (stream type 3),
            or an unknown stream type.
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
            raise EngineAPIError(f"Unknown stream type {stream} in exec output")
    return Demultiplexed(frames, bytes(view[offset:]))
