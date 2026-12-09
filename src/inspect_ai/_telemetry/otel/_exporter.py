"""Builds one OTel trace per sample run from the run's Inspect events.

Requires the `telemetry` extra.
"""

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from logging import getLogger

from opentelemetry import trace as trace_api
from opentelemetry._logs import SeverityNumber
from opentelemetry.context import Context
from opentelemetry.sdk._logs import LoggerProvider, LogRecordProcessor
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.id_generator import IdGenerator, RandomIdGenerator
from opentelemetry.trace import (
    NonRecordingSpan,
    Span,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
)

from inspect_ai._telemetry._ids import otel_sample_span_id, otel_span_id, otel_trace_id
from inspect_ai._util.logger import warn_once
from inspect_ai.event._error import ErrorEvent
from inspect_ai.event._event import Event
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sample_limit import SampleLimitEvent
from inspect_ai.event._sandbox import SandboxEvent
from inspect_ai.event._score import ScoreEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.util._span import AGENT_SPAN_TYPE

from ._mapping import (
    _EVENT_HANDLING,
    EVALUATION_EVENT,
    SAMPLE_LIMIT_EVENT,
    SAMPLE_SPAN_NAME,
    SAMPLE_START_EVENT,
    SPAN_START_EVENT,
    TOOL_CALL_EVENT,
    Attributes,
    SampleIds,
    SpanInfo,
    capture_content,
    common_attributes,
    model_attributes,
    model_span_name,
    nearest_agent_span_id,
    sample_attributes,
    sample_limit_attributes,
    sandbox_attributes,
    sandbox_event_name,
    score_attributes,
    span_attributes,
    span_name,
    span_start_attributes,
    tool_call_attributes,
)

logger = getLogger(__name__)

SERVICE_NAME_ENV = "OTEL_SERVICE_NAME"
DEFAULT_SERVICE_NAME = "inspect_ai"
INSTRUMENTATION_NAME = "inspect_ai"


def otlp_exporter() -> "SampleTraceExporter":
    """Return an exporter that sends batches over OTLP/HTTP.

    The standard `OTEL_EXPORTER_OTLP_*` variables configure the endpoint
    (default `http://localhost:4318`), headers and timeouts.
    """
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )

    return SampleTraceExporter(
        BatchSpanProcessor(OTLPSpanExporter()),
        BatchLogRecordProcessor(OTLPLogExporter()),
    )


@dataclass
class _SampleTrace:
    ids: SampleIds
    trace_id: int
    root: Span
    spans: dict[str, SpanInfo] = field(default_factory=dict)
    """Inspect spans that have begun, for parent links and agent lookups."""
    open: dict[str, Span] = field(default_factory=dict)
    """OTel spans that haven't ended, by Inspect span ID."""
    exported: set[str] = field(default_factory=set)
    """UUIDs of the events already exported."""


class SampleTraceExporter:
    """Turns each sample run's Inspect events into an OTel trace.

    A log record is also emitted when the sample run and each span start.

    Trace and span IDs are derived from Inspect IDs (`_ids`), so a span's
    parent link needs only the parent's Inspect span ID, and the `TRACEPARENT`
    of an exec in a tool refers to the exported tool span. The tracer and
    logger providers are private to the exporter, so a global OTel
    configuration is not affected.
    """

    def __init__(
        self, span_processor: SpanProcessor, log_processor: LogRecordProcessor
    ) -> None:
        """Create an exporter.

        Args:
            span_processor: Receives the spans.
            log_processor: Receives the log records.
        """
        resource = Resource.create(
            {SERVICE_NAME: os.environ.get(SERVICE_NAME_ENV) or DEFAULT_SERVICE_NAME}
        )
        self._ids = _PresetIds()
        self._tracer_provider = TracerProvider(
            resource=resource, id_generator=self._ids
        )
        self._tracer_provider.add_span_processor(span_processor)
        self._tracer = self._tracer_provider.get_tracer(INSTRUMENTATION_NAME)
        self._logger_provider = LoggerProvider(resource=resource)
        self._logger_provider.add_log_record_processor(log_processor)
        self._logger = self._logger_provider.get_logger(INSTRUMENTATION_NAME)
        self._samples: dict[str, _SampleTrace] = {}

    def sample_started(self, ids: SampleIds, time_ns: int) -> None:
        """Start the sample run's root span, unless it has already started.

        Args:
            ids: The sample run's IDs.
            time_ns: Start time, in nanoseconds since the epoch.
        """
        if ids.sample_uuid in self._samples:
            return
        trace_id = int(otel_trace_id(ids.sample_uuid), 16)
        root = self._start_span(
            SAMPLE_SPAN_NAME,
            trace_id=trace_id,
            span_id=int(otel_sample_span_id(ids.sample_uuid), 16),
            parent=Context(),
            attributes=sample_attributes(ids),
            start_ns=time_ns,
        )
        sample = _SampleTrace(ids, trace_id, root)
        self._samples[ids.sample_uuid] = sample
        self._log(sample, SAMPLE_START_EVENT, None, sample_attributes(ids), time_ns)

    def event(self, sample_uuid: str, event: Event) -> None:
        """Export one of a sample run's events.

        Args:
            sample_uuid: UUID of the sample run.
            event: The event, as delivered to `Hooks.on_sample_event`.
        """
        sample = self._samples.get(sample_uuid)
        if sample is None:
            warn_once(
                logger, "OTel export ignores events of samples it didn't see start."
            )
            return
        handling = _EVENT_HANDLING.get(type(event))
        if handling is None:
            warn_once(
                logger,
                f"OTel export skips {type(event).__name__} events, which it doesn't handle.",
            )
            return
        if handling == "skipped":
            return
        # Hooks can receive an event more than once: a ModelEvent comes again
        # after its timing fields are set.
        if event.uuid is not None:
            if event.uuid in sample.exported:
                return
            sample.exported.add(event.uuid)
        match event:
            case SpanBeginEvent():
                self._span_begin(sample, event)
            case SpanEndEvent():
                span = sample.open.pop(event.id, None)
                if span is not None:
                    span.end(_ns(event.timestamp))
            case ModelEvent():
                self._model(sample, event)
            case SandboxEvent():
                target = sample.open.get(event.span_id or "", sample.root)
                target.add_event(
                    sandbox_event_name(event),
                    self._common(sample, event.span_id)
                    | sandbox_attributes(event, capture_content()),
                    _ns(event.timestamp),
                )
            case SampleLimitEvent():
                sample.root.add_event(
                    SAMPLE_LIMIT_EVENT,
                    self._common(sample, event.span_id)
                    | sample_limit_attributes(event),
                    _ns(event.timestamp),
                )
            case ToolEvent():
                self._log(
                    sample,
                    TOOL_CALL_EVENT,
                    event.span_id,
                    tool_call_attributes(event, capture_content()),
                    _ns(event.timestamp),
                )
            case ScoreEvent():
                self._log(
                    sample,
                    EVALUATION_EVENT,
                    event.span_id,
                    score_attributes(event, capture_content()),
                    _ns(event.timestamp),
                )
            case ErrorEvent():
                sample.root.set_status(Status(StatusCode.ERROR, event.error.message))
                sample.root.add_event(
                    "exception",
                    {
                        "exception.message": event.error.message,
                        "exception.stacktrace": event.error.traceback,
                    },
                    _ns(event.timestamp),
                )

    def attempt_ended(self, sample_uuid: str, time_ns: int) -> None:
        """End the spans a failed attempt left open, before the sample is retried.

        Args:
            sample_uuid: UUID of the sample run.
            time_ns: End time, in nanoseconds since the epoch.
        """
        sample = self._samples.get(sample_uuid)
        if sample is not None:
            self._end_open_spans(sample, time_ns)

    def sample_ended(self, sample_uuid: str, error: str | None, time_ns: int) -> None:
        """End the sample run's trace.

        Args:
            sample_uuid: UUID of the sample run.
            error: The sample's error message, if it failed.
            time_ns: End time, in nanoseconds since the epoch.
        """
        sample = self._samples.pop(sample_uuid, None)
        if sample is None:
            return
        self._end_open_spans(sample, time_ns)
        if error is not None:
            sample.root.set_status(Status(StatusCode.ERROR, error))
        sample.root.end(time_ns)

    def eval_ended(self, eval_id: str, time_ns: int) -> None:
        """End the traces of an eval's sample runs that never ended, such as cancelled ones.

        Args:
            eval_id: The eval.
            time_ns: End time, in nanoseconds since the epoch.
        """
        for sample_uuid in [
            uuid
            for uuid, sample in self._samples.items()
            if sample.ids.eval_id == eval_id
        ]:
            self.sample_ended(sample_uuid, None, time_ns)

    def force_flush(self) -> None:
        """Export all finished spans and log records now. Blocks until done."""
        self._tracer_provider.force_flush()
        self._logger_provider.force_flush()

    def _span_begin(self, sample: _SampleTrace, event: SpanBeginEvent) -> None:
        info = SpanInfo(event.id, event.parent_id, event.name, event.type)
        sample.spans[event.id] = info
        parent_agent = (
            nearest_agent_span_id(event.parent_id, sample.spans)
            if info.type == AGENT_SPAN_TYPE
            else None
        )
        sample.open[event.id] = self._start_span(
            span_name(info),
            trace_id=sample.trace_id,
            span_id=self._span_id(sample, event.id),
            parent=self._context(sample, event.parent_id),
            attributes=self._common(sample, event.id)
            | span_attributes(info, parent_agent),
            start_ns=_ns(event.timestamp),
        )
        # Spans are exported when they end, so consumers that follow a sample
        # while it runs learn of a span from this record.
        self._log(
            sample,
            SPAN_START_EVENT,
            event.id,
            span_start_attributes(info, parent_agent),
            _ns(event.timestamp),
        )

    def _model(self, sample: _SampleTrace, event: ModelEvent) -> None:
        start_ns = _ns(event.timestamp)
        span = self._start_span(
            model_span_name(event),
            trace_id=sample.trace_id,
            span_id=None,
            parent=self._context(sample, event.span_id),
            attributes=self._common(sample, event.span_id)
            | model_attributes(event, capture_content()),
            start_ns=start_ns,
            kind=SpanKind.CLIENT,
        )
        if event.error is not None:
            span.set_status(Status(StatusCode.ERROR, event.error))
        span.end(_ns(event.completed) if event.completed is not None else start_ns)

    def _log(
        self,
        sample: _SampleTrace,
        event_name: str,
        span_id: str | None,
        attributes: Attributes,
        time_ns: int,
    ) -> None:
        self._logger.emit(
            timestamp=time_ns,
            context=self._context(sample, span_id),
            severity_number=SeverityNumber.INFO,
            event_name=event_name,
            attributes=self._common(sample, span_id) | attributes,
        )

    def _start_span(
        self,
        name: str,
        *,
        trace_id: int,
        span_id: int | None,
        parent: Context,
        attributes: Attributes,
        start_ns: int,
        kind: SpanKind = SpanKind.INTERNAL,
    ) -> Span:
        self._ids.trace_id = trace_id
        self._ids.span_id = span_id
        return self._tracer.start_span(
            name, context=parent, kind=kind, attributes=attributes, start_time=start_ns
        )

    def _common(self, sample: _SampleTrace, span_id: str | None) -> Attributes:
        return common_attributes(
            sample.ids, nearest_agent_span_id(span_id, sample.spans)
        )

    def _span_id(self, sample: _SampleTrace, span_id: str) -> int:
        return int(otel_span_id(sample.ids.sample_uuid, span_id), 16)

    def _context(self, sample: _SampleTrace, span_id: str | None) -> Context:
        # Spans the exporter never saw begin (the `init` span) aren't exported, so
        # their children and events go under the sample's span instead.
        if span_id is None or span_id not in sample.spans:
            return trace_api.set_span_in_context(sample.root, Context())
        parent = SpanContext(
            trace_id=sample.trace_id,
            span_id=self._span_id(sample, span_id),
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
        return trace_api.set_span_in_context(NonRecordingSpan(parent), Context())

    def _end_open_spans(self, sample: _SampleTrace, time_ns: int) -> None:
        for span in sample.open.values():
            span.end(time_ns)
        sample.open.clear()


class _PresetIds(IdGenerator):
    """Gives the next span the IDs set just before it starts.

    A span without a preset span ID gets a random one. The trace ID is used
    only for root spans; other spans take their parent's.
    """

    def __init__(self) -> None:
        self.trace_id = trace_api.INVALID_TRACE_ID
        self.span_id: int | None = None
        self._random = RandomIdGenerator()

    def generate_trace_id(self) -> int:
        return self.trace_id

    def generate_span_id(self) -> int:
        span_id, self.span_id = self.span_id, None
        return span_id if span_id is not None else self._random.generate_span_id()


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _ns(time: datetime) -> int:
    if time.tzinfo is None:
        time = time.replace(tzinfo=timezone.utc)
    return (time - _EPOCH) // timedelta(microseconds=1) * 1000
