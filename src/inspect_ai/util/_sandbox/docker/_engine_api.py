"""Docker Engine API client for running `exec` without the docker CLI.

Only `exec` uses the API. Compose lifecycle commands and file transfers stay
on the CLI, and both talk to the same daemon because the endpoint comes from
`docker context inspect`.
"""

import json
import os
from logging import getLogger
from typing import Any

from inspect_ai.util._subprocess import subprocess

logger = getLogger(__name__)

_UNIX_SCHEME = "unix://"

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
