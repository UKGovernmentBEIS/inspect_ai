"""Exec registration records, which a correlator joins with kernel events.

With `INSPECT_AGENT_TELEMETRY` set, a sandbox provider calls `register_exec()`
before it runs a command, `exec_started()` once it knows the command's host PID,
and `exec_finished()` after. Both do nothing unless
`INSPECT_EXEC_REGISTRATIONS` is set, and neither raises: a failed write is
logged once per path and the exec goes on.
"""

from datetime import datetime, timezone
from logging import getLogger
from typing import Literal

from pydantic import BaseModel

from inspect_ai._util.file import local_path, url_protocol

from ._context import ExecContext
from ._settings import EXEC_REGISTRATIONS_ENV, exec_registrations_path

logger = getLogger(__name__)


class ExecRegistration(BaseModel):
    """Written before an exec runs."""

    type: Literal["register"] = "register"
    marker: str
    """Value of `INSPECT_EXEC_ID` in the exec's environment."""
    time: datetime
    sample_uuid: str | None
    eval_id: str | None
    run_id: str | None
    epoch: int | None
    span_id: str | None
    """Span current at the exec; for a tool's exec, the tool span."""
    agent_span_id: str | None
    sandbox: str
    """Sandbox provider, e.g. `docker`."""
    project: str | None
    """Docker Compose project."""
    service: str | None
    """Docker Compose service."""
    exec_path: Literal["cli", "api"] | None
    """How the Docker provider ran the exec: `docker compose exec` or the Engine API."""


class ExecStarted(BaseModel):
    """Written once an exec's first process has started (Engine API path only)."""

    type: Literal["exec_started"] = "exec_started"
    marker: str
    time: datetime
    pid: int
    """Host PID of the exec's first process."""
    exec_id: str
    """Docker exec ID."""
    container_id: str
    """Full container ID."""


class ExecFinished(BaseModel):
    """Written after an exec returns or raises. Unknown values are `None`."""

    type: Literal["exec_finished"] = "exec_finished"
    marker: str
    time: datetime
    exit_code: int | None
    pid: int | None
    """Host PID of the exec's first process (Engine API path only)."""
    exec_id: str | None
    """Docker exec ID (Engine API path only)."""
    container_id: str | None
    """Full container ID (Engine API path only)."""
    error: str | None
    """Class name of the exception the exec raised, if it raised."""


def register_exec(
    marker: str,
    context: ExecContext,
    *,
    sandbox: str,
    project: str | None = None,
    service: str | None = None,
    exec_path: Literal["cli", "api"] | None = None,
) -> None:
    """Record that an exec with `marker` is about to start.

    Args:
        marker: The exec's marker.
        context: Inspect IDs current at the exec.
        sandbox: Sandbox provider name.
        project: Docker Compose project, for the Docker provider.
        service: Docker Compose service, for the Docker provider.
        exec_path: Docker exec path, for the Docker provider.
    """
    path = exec_registrations_path()
    if path is None:
        return
    try:
        record = ExecRegistration(
            marker=marker,
            time=datetime.now(timezone.utc),
            sample_uuid=context.sample_uuid,
            eval_id=context.eval_id,
            run_id=context.run_id,
            epoch=context.epoch,
            span_id=context.span_id,
            agent_span_id=context.agent_span_id,
            sandbox=sandbox,
            project=project,
            service=service,
            exec_path=exec_path,
        )
        _append(path, record)
    except Exception as ex:
        _log_failure_once(path, ex)


def exec_started(marker: str, *, pid: int, exec_id: str, container_id: str) -> None:
    """Record that the exec with `marker` has started, with its host PID.

    A correlator can then accept the exec's root process while it runs.

    Args:
        marker: The exec's marker.
        pid: Host PID of the exec's first process.
        exec_id: Docker exec ID.
        container_id: Container the exec runs in.
    """
    path = exec_registrations_path()
    if path is None:
        return
    try:
        record = ExecStarted(
            marker=marker,
            time=datetime.now(timezone.utc),
            pid=pid,
            exec_id=exec_id,
            container_id=container_id,
        )
        _append(path, record)
    except Exception as ex:
        _log_failure_once(path, ex)


def exec_finished(
    marker: str,
    *,
    exit_code: int | None = None,
    pid: int | None = None,
    exec_id: str | None = None,
    container_id: str | None = None,
    error: str | None = None,
) -> None:
    """Record that the exec with `marker` has returned or raised.

    Args:
        marker: The exec's marker.
        exit_code: The command's exit code, if it returned one.
        pid: Host PID of the exec's first process, if known.
        exec_id: Docker exec ID, if known.
        container_id: Container the exec ran in, if known.
        error: Class name of the exception the exec raised, if any.
    """
    path = exec_registrations_path()
    if path is None:
        return
    try:
        record = ExecFinished(
            marker=marker,
            time=datetime.now(timezone.utc),
            exit_code=exit_code,
            pid=pid,
            exec_id=exec_id,
            container_id=container_id,
            error=error,
        )
        _append(path, record)
    except Exception as ex:
        _log_failure_once(path, ex)


def _append(path: str, record: BaseModel) -> None:
    # Appending needs a local file; fsspec's remote filesystems can't append.
    if url_protocol(path) not in (None, "file"):
        raise ValueError(f"{EXEC_REGISTRATIONS_ENV} must be a local path")
    with open(local_path(path), "a", encoding="utf-8") as f:
        f.write(record.model_dump_json() + "\n")


_failed_paths: set[str] = set()


def _log_failure_once(path: str, ex: Exception) -> None:
    if path in _failed_paths:
        return
    _failed_paths.add(path)
    logger.warning(f"Exec registrations are not being written to {path}: {ex}")
