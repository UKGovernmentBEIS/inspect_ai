"""Entries for the cells that are not plain passing tests.

Every (adapter, scenario, mode) cell without a runnable test needs a
`Missing` or `DoesNotApply` entry, and every test that fails today needs a
`Gap` entry naming its fixture and variant. `test_matrix_is_complete` checks
this.
"""

from __future__ import annotations

from .fixtures import Mode
from .scenarios import DoesNotApply, Gap, Missing

TRACKING = "https://github.com/meridianlabs-ai/inspect_ai/issues/580"
"""The issue tracking the first wave's missing fixtures."""


def _missing(adapter: str, scenario: str, *modes: Mode) -> list[Missing]:
    return [Missing(adapter, scenario, mode, TRACKING) for mode in modes]


GAPS: list[Gap] = [
    # An empty 200 stream fails with the SDK's AssertionError instead of
    # being retried as NoStreamDataError.
    Gap(
        "anthropic",
        "empty_stream",
        "streamed",
        "ok.documented.streamed",
        "inspect",
        TRACKING,
    ),
]

# Recorded fixtures (`ok` included) are captured with a provider key by the
# capture scripts; the cells below wait on a capture or on an incident.
MISSING: list[Missing] = [
    # openai-chat: no max_tokens capture, no documented or incident shape yet
    # for a mid-stream error, a safety block or a prompt that is too long
    *_missing("openai", "mid_stream_error", "streamed"),
    *_missing("openai", "content_filter", "streamed", "non_streamed"),
    *_missing("openai", "model_length", "non_streamed"),
    *_missing("openai", "max_tokens", "streamed", "non_streamed"),
    *_missing("openai", "concurrent", "streamed", "non_streamed"),
    *_missing("openai-api", "mid_stream_error", "streamed"),
    *_missing("openai-api", "content_filter", "streamed", "non_streamed"),
    *_missing("openai-api", "model_length", "non_streamed"),
    *_missing("openai-api", "max_tokens", "streamed", "non_streamed"),
    *_missing("openai-api", "concurrent", "streamed", "non_streamed"),
    # anthropic-messages: no max_tokens capture, no streamed refusal
    *_missing("anthropic", "content_filter", "streamed"),
    *_missing("anthropic", "max_tokens", "streamed", "non_streamed"),
    *_missing("anthropic", "concurrent", "streamed", "non_streamed"),
]

DOES_NOT_APPLY: list[DoesNotApply] = []
