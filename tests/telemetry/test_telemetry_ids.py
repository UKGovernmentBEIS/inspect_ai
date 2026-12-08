import hashlib
import re

import pytest

from inspect_ai._telemetry._ids import (
    new_exec_marker,
    otel_span_id,
    otel_trace_id,
    traceparent,
)

TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-01")


def test_markers_are_random_128_bit_hex() -> None:
    markers = {new_exec_marker() for _ in range(100)}
    assert len(markers) == 100
    assert all(re.fullmatch(r"[0-9a-f]{32}", marker) for marker in markers)


def test_trace_id_is_stable_per_sample() -> None:
    assert otel_trace_id("FXsXQERBWtzQTc4r4frawG") == otel_trace_id(
        "FXsXQERBWtzQTc4r4frawG"
    )
    assert otel_trace_id("FXsXQERBWtzQTc4r4frawG") != otel_trace_id(
        "fzqx2MSoXFH3Qg2LxXSQL6"
    )
    assert re.fullmatch(r"[0-9a-f]{32}", otel_trace_id("FXsXQERBWtzQTc4r4frawG"))


def test_span_id_depends_on_sample_and_span() -> None:
    span = otel_span_id("sample-a", "span-1")
    assert re.fullmatch(r"[0-9a-f]{16}", span)
    assert span == otel_span_id("sample-a", "span-1")
    assert span != otel_span_id("sample-b", "span-1")
    assert span != otel_span_id("sample-a", "span-2")


def test_parts_do_not_run_together() -> None:
    assert otel_span_id("ab", "c") != otel_span_id("a", "bc")


def test_trace_and_span_ids_differ_for_the_same_input() -> None:
    assert otel_trace_id("x")[:16] != otel_span_id("x", "")


def test_traceparent_uses_the_derived_ids() -> None:
    match = TRACEPARENT.fullmatch(traceparent("sample-a", "span-1"))
    assert match is not None
    assert match.group(1) == otel_trace_id("sample-a")
    assert match.group(2) == otel_span_id("sample-a", "span-1")


def test_all_zero_digest_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    class ZeroHash:
        def __init__(self, data: bytes) -> None:
            pass

        def digest(self) -> bytes:
            return bytes(32)

    monkeypatch.setattr(hashlib, "sha256", ZeroHash)
    assert otel_trace_id("x") == "0" * 31 + "1"
    assert otel_span_id("x", "y") == "0" * 15 + "1"
    assert traceparent("x", "y") == f"00-{'0' * 31}1-{'0' * 15}1-01"
