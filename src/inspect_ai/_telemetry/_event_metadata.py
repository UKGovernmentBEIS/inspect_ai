"""Exec telemetry that a sandbox provider reports for the exec's `SandboxEvent`.

`ExecResult` has no fields for it, and adding them would change a public type
and the log schema. Instead the event-recording proxy puts an empty
`ExecTelemetry` in a context variable before it calls the provider's `exec`,
and the provider fills it in. Values go in the event's `metadata`. Nothing is
captured unless `INSPECT_AGENT_TELEMETRY` is set.
"""

import contextlib
from contextvars import ContextVar
from typing import Iterator

from pydantic import JsonValue

from ._settings import agent_telemetry_enabled

EXEC_MARKER_KEY = "exec_marker"
HOST_PID_KEY = "host_pid"


class ExecTelemetry:
    """What a provider reported about one exec."""

    def __init__(self) -> None:
        self.marker: str | None = None
        self.host_pid: int | None = None

    def event_metadata(self) -> dict[str, JsonValue] | None:
        """Return the `SandboxEvent.metadata` entries, or `None` if none were reported."""
        metadata: dict[str, JsonValue] = {}
        if self.marker is not None:
            metadata[EXEC_MARKER_KEY] = self.marker
        if self.host_pid is not None:
            metadata[HOST_PID_KEY] = self.host_pid
        return metadata or None


@contextlib.contextmanager
def capture_exec_telemetry() -> Iterator[ExecTelemetry | None]:
    """Collect what a provider reports with `report_exec_telemetry()` in the block.

    Yields `None` when agent telemetry is off.
    """
    if not agent_telemetry_enabled():
        yield None
        return
    captured = ExecTelemetry()
    token = _current.set(captured)
    try:
        yield captured
    finally:
        _current.reset(token)


def report_exec_telemetry(marker: str, host_pid: int | None) -> None:
    """Report an exec's marker and host PID for its sandbox event.

    Does nothing outside `capture_exec_telemetry()`, such as when a provider is
    used without the event-recording proxy.

    Args:
        marker: The exec's marker.
        host_pid: Host PID of the exec's first process, if known.
    """
    captured = _current.get()
    if captured is not None:
        captured.marker = marker
        captured.host_pid = host_pid


_current: ContextVar[ExecTelemetry | None] = ContextVar("exec_telemetry", default=None)
