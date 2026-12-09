"""Where the live correlator reads Tetragon's events: `INSPECT_TETRAGON_SOURCE`."""

import os

TETRAGON_SOURCE_ENV = "INSPECT_TETRAGON_SOURCE"
DEFAULT_TETRAGON_SOURCE = "docker-exec:tetragon"

_DOCKER_EXEC = "docker-exec:"
_GRPC = "grpc:"


def tetragon_source() -> str:
    """Return `INSPECT_TETRAGON_SOURCE`, or the default `docker-exec:tetragon`."""
    return os.environ.get(TETRAGON_SOURCE_ENV) or DEFAULT_TETRAGON_SOURCE


def tetra_command(source: str, *args: str) -> list[str]:
    """Return the command that runs `tetra <args>` against a Tetragon source.

    - `docker-exec:<container>` runs `tetra` in Tetragon's container through the
      current Docker context.
    - `grpc:<host>:<port>` runs a local `tetra` against Tetragon's gRPC server.

    Args:
        source: The source, in one of the forms above.
        *args: Arguments to `tetra`, such as `getevents -o json`.

    Raises:
        ValueError: The source has another form.
    """
    if source.startswith(_DOCKER_EXEC) and len(source) > len(_DOCKER_EXEC):
        return ["docker", "exec", source.removeprefix(_DOCKER_EXEC), "tetra", *args]
    address = source.removeprefix(_GRPC)
    if source.startswith(_GRPC) and ":" in address:
        return ["tetra", "--server-address", address, *args]
    raise ValueError(
        f"{TETRAGON_SOURCE_ENV} must be docker-exec:<container> or "
        f"grpc:<host>:<port>, got {source!r}."
    )


# `docker exec` doesn't stop the process in the container when its client dies,
# but it closes the process's stdin. The script ends `tetra getevents` then, and
# exits when `tetra` does, so the stream still ends if Tetragon goes away.
_GETEVENTS_SCRIPT = """\
exec 3<&0
tetra getevents -o json <&- & p=$!
{ while read -r _; do :; done <&3; kill $p 2>/dev/null; } & w=$!
exec 3<&-
wait $p; s=$?
kill $w 2>/dev/null
exit $s
"""


def events_command(source: str) -> list[str]:
    """Return the command that streams Tetragon's events as JSON lines.

    For a `docker-exec:` source, the command must be run with its stdin a pipe
    that is kept open: when the pipe closes, as it does when the caller exits
    for any reason, `tetra getevents` in the container is stopped.
    """
    if source.startswith(_DOCKER_EXEC) and len(source) > len(_DOCKER_EXEC):
        container = source.removeprefix(_DOCKER_EXEC)
        return ["docker", "exec", "-i", container, "sh", "-c", _GETEVENTS_SCRIPT]
    return tetra_command(source, "getevents", "-o", "json")
