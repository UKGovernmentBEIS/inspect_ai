"""Hooks that export each sample run as an OTel trace when `INSPECT_OTEL_ENABLED` is set.

This module doesn't import OTel. The exporter is imported when the hooks are
first used, so Inspect works without the `telemetry` extra.
"""

import functools
import importlib
import os
import time
from typing import TYPE_CHECKING

import anyio

from inspect_ai._telemetry._settings import correlator_enabled
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.hooks._hooks import (
    Hooks,
    RunEnd,
    SampleAttemptEnd,
    SampleEnd,
    SampleEvent,
    SampleInit,
    SampleStart,
    TaskEnd,
    TaskStart,
    hooks,
)
from inspect_ai.log._log import EvalSampleSummary

from ._mapping import SampleIds

if TYPE_CHECKING:
    from ._exporter import SampleTraceExporter

OTEL_ENABLED_ENV = "INSPECT_OTEL_ENABLED"
OTEL_HOOKS_NAME = "otel"


def otel_switch_on() -> bool:
    """Whether `INSPECT_OTEL_ENABLED` is `1`, `true` or `yes`.

    Read on each call, as `INSPECT_DOCKER_EXEC` is.
    """
    return os.environ.get(OTEL_ENABLED_ENV, "").lower() in ("1", "true", "yes")


def otel_enabled() -> bool:
    """Whether `INSPECT_OTEL_ENABLED` is set and the exporter is installed."""
    return otel_switch_on() and exporter_installed()


def register_otel_hooks() -> None:
    """Register `OTelHooks` once, if `INSPECT_OTEL_ENABLED` is set and the exporter is installed.

    Registering only when enabled keeps the hooks out of Inspect's startup
    message for runs that don't use them.
    """
    global _registered
    if _registered or not otel_enabled():
        return
    hooks(
        name=OTEL_HOOKS_NAME, description="Exports sample runs as OpenTelemetry traces."
    )(OTelHooks)
    _registered = True


def check_otel_settings() -> None:
    """Raise if `INSPECT_OTEL_ENABLED` is set and the `telemetry` extra isn't installed.

    Called at eval startup, so the run stops before any sample starts.

    Raises:
        PrerequisiteError: The exporter isn't installed.
    """
    if otel_switch_on() and not exporter_installed():
        raise PrerequisiteError(
            f"{OTEL_ENABLED_ENV} is set, but the OTel exporter isn't installed. "
            "Install it with `pip install inspect_ai[telemetry]`, or unset "
            f"{OTEL_ENABLED_ENV}."
        )


class OTelHooks(Hooks):
    """Exports each sample run as an OTel trace, with a log record per tool call and score."""

    def __init__(self, exporter: "SampleTraceExporter | None" = None) -> None:
        """Create the hooks.

        Args:
            exporter: The exporter to use. By default, an OTLP/HTTP exporter is
                created on first use.
        """
        self._exporter = exporter
        self._task_names: dict[str, str] = {}

    def enabled(self) -> bool:
        return otel_enabled()

    def needs_full_sample(self) -> bool:
        return False

    async def on_task_start(self, data: TaskStart) -> None:
        self._task_names[data.eval_id] = data.spec.task

    async def on_sample_init(self, data: SampleInit) -> None:
        self._sample_started(
            data.eval_set_id, data.run_id, data.eval_id, data.sample_id, data.summary
        )

    async def on_sample_start(self, data: SampleStart) -> None:
        # Only the first attempt calls on_sample_init.
        self._sample_started(
            data.eval_set_id, data.run_id, data.eval_id, data.sample_id, data.summary
        )

    async def on_sample_event(self, data: SampleEvent) -> None:
        self._get_exporter().event(data.sample_id, data.event)

    async def on_sample_attempt_end(self, data: SampleAttemptEnd) -> None:
        if data.will_retry:
            self._get_exporter().attempt_ended(data.sample_id, time.time_ns())

    async def on_sample_end(self, data: SampleEnd) -> None:
        error = data.sample.error
        self._get_exporter().sample_ended(
            data.sample_id,
            error.message if error is not None else None,
            time.time_ns(),
            telemetry_complete=_correlator_telemetry_complete(data.sample_id),
        )

    async def on_task_end(self, data: TaskEnd) -> None:
        self._get_exporter().eval_ended(data.eval_id, time.time_ns())
        self._task_names.pop(data.eval_id, None)

    async def on_run_end(self, data: RunEnd) -> None:
        # The batch processors export from their own threads; this waits for them.
        if self._exporter is not None:
            await anyio.to_thread.run_sync(self._exporter.force_flush)

    def _sample_started(
        self,
        eval_set_id: str | None,
        run_id: str,
        eval_id: str,
        sample_uuid: str,
        summary: EvalSampleSummary,
    ) -> None:
        ids = SampleIds(
            sample_uuid=sample_uuid,
            eval_id=eval_id,
            run_id=run_id,
            eval_set_id=eval_set_id,
            sample_id=summary.id,
            epoch=summary.epoch,
            task_name=self._task_names.get(eval_id),
        )
        self._get_exporter().sample_started(ids, time.time_ns())

    def _get_exporter(self) -> "SampleTraceExporter":
        if self._exporter is None:
            from ._exporter import otlp_exporter

            self._exporter = otlp_exporter()
        return self._exporter


def _correlator_telemetry_complete(sample_uuid: str) -> bool | None:
    if not correlator_enabled():
        return None
    from inspect_ai._telemetry.correlator._hooks import telemetry_complete

    return telemetry_complete(sample_uuid)


@functools.cache
def exporter_installed() -> bool:
    """Whether the `telemetry` extra's OTel SDK and OTLP/HTTP exporter can be imported."""
    try:
        importlib.import_module("opentelemetry.sdk.trace")
        importlib.import_module("opentelemetry.exporter.otlp.proto.http")
    except ImportError:
        return False
    return True


_registered = False
