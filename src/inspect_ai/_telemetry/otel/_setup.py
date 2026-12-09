"""OTel providers whose span IDs are set by the caller, shared by Inspect's exporters.

Requires the `telemetry` extra.
"""

import os
import threading
from typing import NamedTuple

from opentelemetry import trace as trace_api
from opentelemetry._logs import Logger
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
    TraceFlags,
    Tracer,
)
from opentelemetry.util.types import Attributes

SERVICE_NAME_ENV = "OTEL_SERVICE_NAME"
DEFAULT_SERVICE_NAME = "inspect_ai"
INSTRUMENTATION_NAME = "inspect_ai"

# No semantic convention fits: `service.namespace` groups services, and
# `telemetry.distro.*` describes the instrumentation package.
EMITTER_ATTRIBUTE = "inspect.emitter"
HARNESS_EMITTER = "harness"
CORRELATOR_EMITTER = "correlator"

TELEMETRY_COMPLETE_ATTRIBUTE = "inspect.telemetry.complete"


def service_name() -> str:
    """Return `OTEL_SERVICE_NAME` or `inspect_ai`."""
    return os.environ.get(SERVICE_NAME_ENV) or DEFAULT_SERVICE_NAME


class Processors(NamedTuple):
    spans: SpanProcessor
    logs: LogRecordProcessor


def otlp_processors(schedule_delay_millis: int | None = None) -> Processors:
    """Return batch processors that send over OTLP/HTTP.

    The standard `OTEL_EXPORTER_OTLP_*` variables configure the endpoint
    (default `http://localhost:4318`), headers and timeouts.

    Args:
        schedule_delay_millis: Longest wait before a batch is sent. The OTel
            default (`OTEL_BSP_SCHEDULE_DELAY`, 5 s) applies when `None`.
    """
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )

    return Processors(
        BatchSpanProcessor(
            OTLPSpanExporter(), schedule_delay_millis=schedule_delay_millis
        ),
        BatchLogRecordProcessor(
            OTLPLogExporter(), schedule_delay_millis=schedule_delay_millis
        ),
    )


class PresetIds(IdGenerator):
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


class Providers:
    """A tracer and a logger with private providers, so a global OTel setup is unaffected."""

    def __init__(self, processors: Processors, emitter: str) -> None:
        """Create the providers.

        The resource's `service.name` is `service_name()`.

        Args:
            processors: Receive the spans and log records.
            emitter: The `inspect.emitter` resource attribute: the process
                that sends the telemetry, `harness` or `correlator`.
        """
        resource = Resource.create(
            {SERVICE_NAME: service_name(), EMITTER_ATTRIBUTE: emitter}
        )
        self._ids = PresetIds()
        self.tracer_provider = TracerProvider(resource=resource, id_generator=self._ids)
        self.tracer_provider.add_span_processor(processors.spans)
        self.tracer: Tracer = self.tracer_provider.get_tracer(INSTRUMENTATION_NAME)
        self.logger_provider = LoggerProvider(resource=resource)
        self.logger_provider.add_log_record_processor(processors.logs)
        self.logger: Logger = self.logger_provider.get_logger(INSTRUMENTATION_NAME)

    def start_span(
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
        """Start a span with the given IDs; `span_id=None` gives a random one."""
        self._ids.trace_id = trace_id
        self._ids.span_id = span_id
        return self.tracer.start_span(
            name, context=parent, kind=kind, attributes=attributes, start_time=start_ns
        )

    def force_flush(self) -> None:
        """Export all finished spans and log records now. Blocks until done."""
        self.tracer_provider.force_flush()
        self.logger_provider.force_flush()

    def shutdown(self, timeout: float) -> bool:
        """Export what is queued and stop the processors' threads, waiting at most `timeout` seconds.

        The SDK's flush doesn't apply its timeout to an export that is retrying
        (opentelemetry-python#4568), so the shutdown runs in a daemon thread,
        which is left to finish or to end with the process.

        Returns:
            Whether the shutdown finished in time.
        """
        thread = threading.Thread(
            target=self._shutdown, name="otel-shutdown", daemon=True
        )
        thread.start()
        thread.join(timeout)
        return not thread.is_alive()

    def _shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.logger_provider.shutdown()


def span_context(trace_id: int, span_id: int) -> Context:
    """Return a context whose current span is the given span, which may be exported elsewhere."""
    parent = SpanContext(
        trace_id=trace_id,
        span_id=span_id,
        is_remote=False,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    return trace_api.set_span_in_context(NonRecordingSpan(parent), Context())
