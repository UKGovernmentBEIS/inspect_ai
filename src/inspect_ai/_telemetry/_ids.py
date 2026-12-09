"""Exec markers, and OpenTelemetry trace and span IDs derived from Inspect IDs.

The OTel IDs are hashes of Inspect IDs, so the code that sets `TRACEPARENT` on
an exec and an exporter that reads events later compute the same IDs without
sharing state.
"""

import hashlib
import secrets

EXEC_MARKER_ENV = "INSPECT_EXEC_ID"
"""Environment variable that carries an exec's marker into the sandbox."""

TRACEPARENT_ENV = "TRACEPARENT"
"""W3C Trace Context parent, as passed to child processes (OTel env carriers)."""


def new_exec_marker() -> str:
    """Return a random 128-bit exec marker as 32 lowercase hex digits."""
    return secrets.token_hex(16)


def otel_trace_id(sample_uuid: str) -> str:
    """Return the OTel trace ID (32 hex digits) for a sample run.

    Args:
        sample_uuid: The sample run's UUID.
    """
    return _derive("trace", [sample_uuid], 16)


def otel_span_id(sample_uuid: str, span_id: str) -> str:
    """Return the OTel span ID (16 hex digits) for an Inspect span.

    The sample UUID is included because a span-ID provider can make Inspect
    span IDs repeat across samples.

    Args:
        sample_uuid: UUID of the sample run the span belongs to.
        span_id: The Inspect span ID.
    """
    return _derive("span", [sample_uuid, span_id], 8)


def otel_sample_span_id(sample_uuid: str) -> str:
    """Return the OTel span ID (16 hex digits) for a sample run's root span.

    Args:
        sample_uuid: The sample run's UUID.
    """
    return _derive("sample", [sample_uuid], 8)


def otel_process_span_id(sample_uuid: str, exec_id: str) -> str:
    """Return the OTel span ID (16 hex digits) for a process in a sample's sandbox.

    Args:
        sample_uuid: UUID of the sample run the process is attributed to.
        exec_id: Tetragon's `exec_id` for the process.
    """
    return _derive("process", [sample_uuid, exec_id], 8)


def traceparent(sample_uuid: str, span_id: str) -> str:
    """Return a W3C `traceparent` value with an Inspect span as the parent.

    Args:
        sample_uuid: UUID of the sample run, which determines the trace ID.
        span_id: The Inspect span ID of the parent span.
    """
    trace_id = otel_trace_id(sample_uuid)
    parent_id = otel_span_id(sample_uuid, span_id)
    return f"00-{trace_id}-{parent_id}-01"


def _derive(kind: str, parts: list[str], size: int) -> str:
    # NUL separates the parts, since it can't occur in Inspect IDs.
    value = "\0".join(["inspect_ai", kind, *parts]).encode()
    digest = bytearray(hashlib.sha256(value).digest()[:size])
    # W3C Trace Context treats an all-zero ID as invalid.
    if not any(digest):
        digest[-1] = 1
    return digest.hex()
