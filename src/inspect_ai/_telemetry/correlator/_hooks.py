"""Starts the live correlator for an eval run when `INSPECT_CORRELATOR` is set.

`start_correlator()` checks the prerequisites and starts the supervised child
before the run's samples start. `CorrelatorHooks` passes sample starts and
ends to it, and stops it when the run ends.
"""

import shlex
import sys
from logging import getLogger

import anyio

from inspect_ai._util.error import PrerequisiteError
from inspect_ai.hooks._hooks import (
    Hooks,
    RunEnd,
    SampleEnd,
    SampleInit,
    SampleStart,
    hooks,
)
from inspect_ai.util._sandbox.docker._engine_api import (
    docker_endpoint,
    docker_exec_mode,
)
from inspect_ai.util._subprocess import subprocess

from .._registrations import add_registration_listener, remove_registration_listener
from .._settings import CORRELATOR_ENV, check_telemetry_settings, correlator_enabled
from ..otel._hooks import exporter_installed
from ._protocol import SampleEnded, SampleStarted
from ._source import TETRAGON_SOURCE_ENV, tetra_command, tetragon_source
from ._supervisor import CorrelatorSupervisor

logger = getLogger(__name__)

CORRELATOR_HOOKS_NAME = "correlator"
READY_TIMEOUT = 30.0
STATUS_TIMEOUT = 15

_supervisor: CorrelatorSupervisor | None = None
_registered = False


def register_correlator_hooks() -> None:
    """Register `CorrelatorHooks` once, if `INSPECT_CORRELATOR` is set."""
    global _registered
    if _registered or not correlator_enabled():
        return
    hooks(
        name=CORRELATOR_HOOKS_NAME,
        description="Attributes sandbox processes to tool calls (live correlator).",
    )(CorrelatorHooks)
    _registered = True


async def check_correlator_prerequisites() -> str:
    """Check what the correlator needs, and return the Tetragon source.

    Raises:
        PrerequisiteError: Agent telemetry is off, the telemetry extra isn't
            installed, exec wouldn't use the Engine API, or Tetragon can't be
            reached through `INSPECT_TETRAGON_SOURCE`.
    """
    check_telemetry_settings()
    if not exporter_installed():
        raise PrerequisiteError(
            f"{CORRELATOR_ENV} is set, but the OTel exporter it sends spans with "
            "isn't installed. Install it with `pip install inspect_ai[telemetry]`, "
            f"or unset {CORRELATOR_ENV}."
        )
    try:
        mode = docker_exec_mode()
    except ValueError as ex:
        raise PrerequisiteError(str(ex)) from ex
    if mode != "api":
        raise PrerequisiteError(
            f"{CORRELATOR_ENV} is set, but INSPECT_DOCKER_EXEC is '{mode}'. The "
            "correlator needs each exec's host PID, which only the Engine API exec "
            f"path reports. Set INSPECT_DOCKER_EXEC=api, or unset {CORRELATOR_ENV}."
        )
    if await docker_endpoint() is None:
        raise PrerequisiteError(
            f"{CORRELATOR_ENV} is set, but the Docker endpoint isn't a Unix socket, "
            "so exec would fall back to `docker compose exec`, which reports no "
            "host PID. Use a Docker context or DOCKER_HOST with a unix:// endpoint "
            f"(see `docker context inspect`), or unset {CORRELATOR_ENV}."
        )
    source = tetragon_source()
    try:
        command = tetra_command(source, "status")
    except ValueError as ex:
        raise PrerequisiteError(str(ex)) from ex
    problem: str | None = None
    try:
        result = await subprocess(command, timeout=STATUS_TIMEOUT)
    except (FileNotFoundError, TimeoutError) as ex:
        problem = repr(ex)
    else:
        if not result.success or "running" not in result.stdout:
            problem = (result.stderr or result.stdout).strip() or (
                f"exit code {result.returncode}"
            )
    if problem is not None:
        raise PrerequisiteError(
            f"{CORRELATOR_ENV} is set, but Tetragon can't be reached through "
            f"{TETRAGON_SOURCE_ENV}={source!r}: `{shlex.join(command)}` failed: "
            f"{problem}. Start Tetragon, set {TETRAGON_SOURCE_ENV}, or unset "
            f"{CORRELATOR_ENV}."
        )
    return source


async def start_correlator() -> None:
    """Start the correlator for a run, if `INSPECT_CORRELATOR` is set.

    Waits until the child is reading Tetragon's events, so the run's first
    execs are seen.

    Raises:
        PrerequisiteError: A prerequisite is missing, or the child didn't
            become ready.
    """
    if not correlator_enabled():
        return
    source = await check_correlator_prerequisites()
    # Registered here as well, for runs that didn't go through `init_hooks()`.
    register_correlator_hooks()
    from ._export import OTelGapExporter

    command = [
        sys.executable,
        "-m",
        "inspect_ai._telemetry.correlator",
        "live",
        "--otlp",
        "--source",
        source,
    ]
    await run_correlator(CorrelatorSupervisor(command, gap_exporter=OTelGapExporter()))


async def run_correlator(
    supervisor: CorrelatorSupervisor, ready_timeout: float = READY_TIMEOUT
) -> None:
    """Start `supervisor` as the run's correlator, once its child is ready.

    Raises:
        PrerequisiteError: The child didn't become ready in time.
    """
    global _supervisor
    if _supervisor is not None:
        await stop_correlator()
    supervisor.start()
    try:
        ready = await anyio.to_thread.run_sync(
            supervisor.wait_ready, ready_timeout, abandon_on_cancel=True
        )
    except BaseException:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(supervisor.stop)
        raise
    if not ready:
        await anyio.to_thread.run_sync(supervisor.stop)
        raise PrerequisiteError(
            f"{CORRELATOR_ENV} is set, but the correlator didn't start reading "
            f"Tetragon's events within {ready_timeout:g} seconds. Its log messages "
            "are above."
        )
    _supervisor = supervisor
    add_registration_listener(supervisor.send)


async def stop_correlator() -> None:
    """Stop the run's correlator, if one is running."""
    global _supervisor
    supervisor, _supervisor = _supervisor, None
    if supervisor is not None:
        remove_registration_listener(supervisor.send)
        await anyio.to_thread.run_sync(supervisor.stop)


def telemetry_complete(sample_uuid: str) -> bool | None:
    """Whether no correlator gap affected the sample, or `None` without a correlator."""
    supervisor = _supervisor
    return supervisor.sample_complete(sample_uuid) if supervisor is not None else None


def current_supervisor() -> CorrelatorSupervisor | None:
    """The running correlator's supervisor, if any."""
    return _supervisor


class CorrelatorHooks(Hooks):
    """Tells the correlator when samples start and end, and stops it at run end."""

    def enabled(self) -> bool:
        return correlator_enabled()

    async def on_sample_init(self, data: SampleInit) -> None:
        self._send_start(data.sample_id)

    async def on_sample_start(self, data: SampleStart) -> None:
        # Only the first attempt calls on_sample_init.
        self._send_start(data.sample_id)

    async def on_sample_end(self, data: SampleEnd) -> None:
        if _supervisor is not None:
            _supervisor.send(SampleEnded(sample_uuid=data.sample_id))

    async def on_run_end(self, data: RunEnd) -> None:
        await stop_correlator()

    def _send_start(self, sample_uuid: str) -> None:
        if _supervisor is not None:
            _supervisor.send(SampleStarted(sample_uuid=sample_uuid))
