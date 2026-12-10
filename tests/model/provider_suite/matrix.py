"""Entries for the cells that are not plain passing tests.

Every (adapter, scenario, mode) cell without a runnable test needs a
`Missing` or `DoesNotApply` entry, and every test that fails today needs a
`Gap` entry naming its fixture and variant. `test_matrix_is_complete` checks
this.
"""

from __future__ import annotations

from aiohttp import ClientPayloadError

from .fixtures import Mode
from .scenarios import DoesNotApply, Gap, Missing

TRACKING = "https://github.com/meridianlabs-ai/inspect_ai/issues/580"
"""The issue tracking the first wave's missing fixtures."""

BEDROCK_STREAM_RETRY = "https://github.com/meridianlabs-ai/inspect_ai/issues/664"
"""The bug: Inspect does not retry a cut-off Bedrock stream or one with no stop
reason."""


def _missing(adapter: str, scenario: str, *modes: Mode) -> list[Missing]:
    return [Missing(adapter, scenario, mode, TRACKING) for mode in modes]


GAPS: list[Gap] = [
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
    # Inspect does not retry a Bedrock stream that is cut off or that ends
    # before its stop reason
    Gap(
        "bedrock",
        "connection_dropped",
        "streamed",
        "ok.recorded.streamed",
        "inspect",
        BEDROCK_STREAM_RETRY,
        raises=ClientPayloadError,
        origin="aiohttp",
    ),
    Gap(
        "bedrock",
        "empty_stream",
        "streamed",
        "ok.recorded.streamed",
        "inspect",
        BEDROCK_STREAM_RETRY,
        raises=RuntimeError,
        origin="inspect_ai.model._providers.bedrock",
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
    # bedrock-converse: a safety block, and a model_length rejection Inspect
    # classifies (Nova's "Input Tokens Exceeded" is raised as an error today)
    *_missing("bedrock", "content_filter", "streamed", "non_streamed"),
    *_missing("bedrock", "model_length", "non_streamed"),
    # xai-grpc: a mid-stream error and a streamed safety block
    *_missing("grok", "mid_stream_error", "streamed"),
    *_missing("grok", "content_filter", "streamed"),
]

DOES_NOT_APPLY: list[DoesNotApply] = []
