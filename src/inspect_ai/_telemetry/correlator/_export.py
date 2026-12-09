"""Sends the live correlator's output over OTLP. Requires the `telemetry` extra.

Each attributed process becomes a span from its start until it exited or was
replaced by `execve`. A process linked to an exec is a child of the exec's
span, normally the tool span; any other process in a sample's container is a
child of the sample's root span. Span IDs come from `_ids`, so the spans join
the trace that Inspect's exporter sends without shared state. Each event
record, correction and missing root is also a log record in its span's context.
"""

import json
import os
from logging import getLogger

from opentelemetry._logs import SeverityNumber
from opentelemetry.context import Context
from opentelemetry.trace import Status, StatusCode
from opentelemetry.util.types import AttributeValue

from .._ids import (
    otel_process_span_id,
    otel_sample_span_id,
    otel_span_id,
    otel_trace_id,
)
from ..otel._mapping import capture_content
from ..otel._setup import (
    CORRELATOR_EMITTER,
    HARNESS_EMITTER,
    TELEMETRY_COMPLETE_ATTRIBUTE,
    Providers,
    otlp_processors,
    span_context,
)
from ._attribute import ProcessAttribution
from ._live import EventOutput, ProcessSpan, RootMissingOutput
from ._records import ROOT_MISSING_TYPE
from ._tetragon import Process

logger = getLogger(__name__)

ROOT_MISSING_SPAN = ROOT_MISSING_TYPE
CORRECTION_EVENT = "inspect.process.correction"

# Short, so process spans reach the collector within a second of being ended.
SCHEDULE_DELAY_MILLIS = 500
CLOSE_TIMEOUT = 3.0
"""Seconds to export what is queued when closing, so run end doesn't wait long
for an unreachable collector."""


class OTelSink:
    """Exports the live correlator's output as spans and log records."""

    def __init__(self, providers: Providers | None = None) -> None:
        """Create a sink.

        Args:
            providers: Where to send spans and log records. By default, OTLP/HTTP
                with `inspect.emitter=correlator`.
        """
        self._providers = providers or Providers(
            otlp_processors(SCHEDULE_DELAY_MILLIS), CORRELATOR_EMITTER
        )

    def event(self, output: EventOutput) -> None:
        event, attribution = output.event, output.attribution
        sample_uuid = attribution.sample_uuid
        if sample_uuid is None:
            return
        attributes = _process_attributes(event.process, attribution)
        attributes["inspect.clone_parent"] = event.clone_parent
        if event.parent is not None and event.parent.pid is not None:
            attributes["process.parent_pid"] = event.parent.pid
        if output.corrects is not None:
            previous = output.corrects
            attributes["inspect.correction"] = True
            attributes["inspect.previous_attribution"] = previous.attribution
            if previous.exec is not None:
                attributes["inspect.previous_exec_marker"] = previous.exec.marker
        self._providers.logger.emit(
            timestamp=event.time,
            context=span_context(
                _trace_id(sample_uuid),
                int(otel_process_span_id(sample_uuid, event.process.exec_id), 16),
            ),
            severity_number=SeverityNumber.WARN
            if attribution.attribution == "forged_marker"
            else SeverityNumber.INFO,
            event_name=CORRECTION_EVENT
            if output.corrects is not None
            else f"inspect.{event.kind}",
            body=json.dumps(output.record),
            attributes=attributes,
        )

    def process_span(self, span: ProcessSpan) -> None:
        attribution, process = span.attribution, span.process
        attributes = _process_attributes(process, attribution)
        attributes["inspect.process.ended_by"] = span.ended_by
        first = span.exec_event or span.exit_event
        if (
            first is not None
            and first.parent is not None
            and first.parent.pid is not None
        ):
            attributes["process.parent_pid"] = first.parent.pid
        attributes["inspect.clone_parent"] = span.clone_parent
        if span.exit_event is not None:
            exit = span.exit_event.raw.get("process_exit", {})
            for key, name in (
                ("status", "process.exit.code"),
                ("signal", "inspect.process.signal"),
            ):
                value = exit.get(key)
                if isinstance(value, int | str) and value != "":
                    attributes[name] = value
        if capture_content() and span.exec_event is not None:
            arguments = span.exec_event.raw["process_exec"]["process"].get("arguments")
            attributes["process.command_line"] = " ".join(
                part for part in (process.binary, arguments) if isinstance(part, str)
            )
        # OTel's CLI span convention: the span name is the executable's name.
        otel_span = self._providers.start_span(
            _short_name(process.binary),
            trace_id=_trace_id(span.sample_uuid),
            span_id=int(otel_process_span_id(span.sample_uuid, process.exec_id), 16),
            parent=self._parent(span.sample_uuid, attribution),
            attributes=attributes,
            start_ns=span.start,
        )
        if attribution.attribution == "forged_marker":
            otel_span.set_status(Status(StatusCode.ERROR, "forged marker"))
        otel_span.end(span.end)

    def root_missing(self, output: RootMissingOutput) -> None:
        exec = output.missing.exec
        if exec.sample_uuid is None:
            return
        attributes: dict[str, AttributeValue] = {
            key: value
            for key, value in output.record.items()
            if key != "type" and isinstance(value, str | int)
        }
        parent = self._parent(
            exec.sample_uuid, ProcessAttribution("root", exec.sample_uuid, exec)
        )
        if output.withdrawn:
            # The span reporting the missing root was exported and can't be removed.
            self._providers.logger.emit(
                timestamp=exec.finished or exec.registered,
                context=parent,
                severity_number=SeverityNumber.INFO,
                event_name=CORRECTION_EVENT,
                body=json.dumps(output.record),
                attributes=attributes,
            )
            return
        otel_span = self._providers.start_span(
            ROOT_MISSING_SPAN,
            trace_id=_trace_id(exec.sample_uuid),
            span_id=None,
            parent=parent,
            attributes=attributes,
            start_ns=exec.registered,
        )
        otel_span.set_status(
            Status(StatusCode.ERROR, f"no root process event ({output.missing.reason})")
        )
        otel_span.end(exec.finished or exec.registered)
        self._providers.logger.emit(
            timestamp=exec.finished or exec.registered,
            context=parent,
            severity_number=SeverityNumber.WARN,
            event_name=ROOT_MISSING_TYPE,
            body=json.dumps(output.record),
            attributes=attributes,
        )

    def close(self) -> None:
        if not self._providers.shutdown(CLOSE_TIMEOUT):
            logger.warning(
                f"Exporting process telemetry didn't finish within {CLOSE_TIMEOUT:g} s."
            )

    def _parent(self, sample_uuid: str, attribution: ProcessAttribution) -> Context:
        exec = attribution.exec
        span_id = (
            otel_span_id(sample_uuid, exec.span_id)
            if exec is not None and exec.span_id is not None
            else otel_sample_span_id(sample_uuid)
        )
        return span_context(_trace_id(sample_uuid), int(span_id, 16))


def _short_name(binary: str | None) -> str:
    if binary is None:
        return "unknown"
    # runc runs a copy of itself as /proc/self/fd/<n>.
    return binary if binary.startswith("/proc/") else os.path.basename(binary)


def _trace_id(sample_uuid: str) -> int:
    return int(otel_trace_id(sample_uuid), 16)


def _process_attributes(
    process: Process, attribution: ProcessAttribution
) -> dict[str, AttributeValue]:
    exec = attribution.exec
    values: dict[str, AttributeValue | None] = {
        "inspect.attribution": attribution.attribution,
        "inspect.sample.uuid": attribution.sample_uuid,
        "inspect.span.id": exec.span_id if exec else None,
        "inspect.agent.span_id": exec.agent_span_id if exec else None,
        "inspect.exec.marker": exec.marker if exec else None,
        "inspect.process.marker": process.marker,
        "inspect.process.exec_id": process.exec_id,
        "inspect.process.parent_exec_id": process.parent_exec_id,
        "process.pid": process.pid,
        "process.executable.name": _short_name(process.binary)
        if process.binary
        else None,
        "process.executable.path": process.binary,
        "container.id": process.container,
    }
    return {k: v for k, v in values.items() if v is not None}


GAP_SPAN = "telemetry_gap"


class OTelGapExporter:
    """Exports correlator gaps as `telemetry_gap` spans under samples' root spans.

    Runs in the Inspect process, from the supervisor's thread.
    """

    def __init__(self, providers: Providers | None = None) -> None:
        """Create an exporter.

        Args:
            providers: Where to send spans and log records. By default, OTLP/HTTP
                with `inspect.emitter=harness`.
        """
        self._providers = providers or Providers(
            otlp_processors(SCHEDULE_DELAY_MILLIS), HARNESS_EMITTER
        )

    def gap(self, sample_uuid: str, start_ns: int, end_ns: int, reason: str) -> None:
        attributes: dict[str, AttributeValue] = {
            "inspect.sample.uuid": sample_uuid,
            "inspect.telemetry_gap.reason": reason,
            "inspect.telemetry_gap.seconds": (end_ns - start_ns) / 1e9,
            # The root span may have been exported with `true` before the gap.
            TELEMETRY_COMPLETE_ATTRIBUTE: False,
        }
        parent = span_context(
            _trace_id(sample_uuid), int(otel_sample_span_id(sample_uuid), 16)
        )
        span = self._providers.start_span(
            GAP_SPAN,
            trace_id=_trace_id(sample_uuid),
            span_id=None,
            parent=parent,
            attributes=attributes,
            start_ns=start_ns,
        )
        span.end(end_ns)
        self._providers.logger.emit(
            timestamp=start_ns,
            context=parent,
            severity_number=SeverityNumber.WARN,
            event_name=GAP_SPAN,
            body=f"No live process telemetry for {(end_ns - start_ns) / 1e9:.1f} s ({reason}).",
            attributes=attributes,
        )

    def close(self) -> None:
        if not self._providers.shutdown(CLOSE_TIMEOUT):
            logger.warning(
                f"Exporting correlator gaps didn't finish within {CLOSE_TIMEOUT:g} s."
            )
