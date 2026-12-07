"""Entries for the cells that are not plain passing tests.

Every (adapter, scenario, mode) cell without a runnable test needs a
`Missing` or `DoesNotApply` entry, and every test that fails today needs a
`Gap` entry naming its fixture and variant. `test_matrix_is_complete` checks
this.
"""

from __future__ import annotations

from botocore.exceptions import ConnectionClosedError

from .fixtures import Mode
from .scenarios import DoesNotApply, Gap, Missing

TRACKING = "https://github.com/meridianlabs-ai/inspect_ai/issues/580"
"""The issue tracking the first wave's missing fixtures."""


def _missing(adapter: str, scenario: str, *modes: Mode) -> list[Missing]:
    return [Missing(adapter, scenario, mode, TRACKING) for mode in modes]


GAPS: list[Gap] = [
    # google-genai retries a failed connection once, after a wait, without
    # reporting the retry
    *[
        Gap(
            "google",
            "connection_dropped",
            mode,
            f"ok.recorded.{mode}",
            "sdk",
            TRACKING,
            check="retry_reported",
        )
        for mode in ("streamed", "non_streamed")
    ],
    # gRPC retries UNAVAILABLE natively in the xAI SDK, without reporting the
    # retry: a served UNAVAILABLE status, and a connection dropped before the
    # response, which the client sees as UNAVAILABLE
    *[
        Gap("grok", scenario, mode, fixture, "sdk", TRACKING, check="retry_reported")
        for mode in ("streamed", "non_streamed")
        for scenario, fixture in [
            ("transient", "transient.unavailable.both"),
            ("connection_dropped", f"ok.recorded.{mode}"),
        ]
    ],
    # with botocore's retries off, Inspect does not retry a response cut short
    Gap(
        "bedrock",
        "connection_dropped",
        "non_streamed",
        "ok.documented.non_streamed",
        "inspect",
        TRACKING,
        raises=ConnectionClosedError,
        origin="aiobotocore",
    ),
]

# These cells wait on an incident or a documented error shape.
MISSING: list[Missing] = [
    # openai-chat: a mid-stream error and a safety block
    *_missing("openai", "mid_stream_error", "streamed"),
    *_missing("openai", "content_filter", "streamed", "non_streamed"),
    *_missing("openai-api", "mid_stream_error", "streamed"),
    *_missing("openai-api", "content_filter", "streamed", "non_streamed"),
    # anthropic-messages: a streamed refusal
    *_missing("anthropic", "content_filter", "streamed"),
    # openai-responses: a safety block
    *_missing("openai-responses", "content_filter", "streamed", "non_streamed"),
    # google-genai: a mid-stream error and a safety block
    *_missing("google", "mid_stream_error", "streamed"),
    *_missing("google", "content_filter", "streamed", "non_streamed"),
    # bedrock-converse: no recorded capture yet (it needs AWS credentials), so
    # no streamed ok, non-streamed max_tokens or model_length; nor a safety block
    *_missing(
        "bedrock",
        "rate_limit",
        "streamed",
    ),
    *_missing("bedrock", "transient", "streamed"),
    *_missing("bedrock", "mid_stream_error", "streamed"),
    *_missing("bedrock", "connection_dropped", "streamed"),
    *_missing("bedrock", "empty_stream", "streamed"),
    *_missing("bedrock", "content_filter", "streamed", "non_streamed"),
    *_missing("bedrock", "model_length", "non_streamed"),
    *_missing("bedrock", "max_tokens", "non_streamed"),
    *_missing("bedrock", "concurrent", "streamed", "non_streamed"),
    # xai-grpc: a mid-stream error and a streamed safety block
    *_missing("grok", "mid_stream_error", "streamed"),
    *_missing("grok", "content_filter", "streamed"),
]

DOES_NOT_APPLY: list[DoesNotApply] = []
