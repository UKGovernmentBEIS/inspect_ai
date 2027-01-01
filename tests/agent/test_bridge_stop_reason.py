"""The stop reason a bridged client sees when output fails its schema."""

from __future__ import annotations

from typing import Any

import pytest

from inspect_ai.agent._agent import AgentState
from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request
from inspect_ai.agent._bridge.completions import inspect_completions_api_request
from inspect_ai.agent._bridge.google_api import inspect_google_api_request
from inspect_ai.agent._bridge.responses import inspect_responses_api_request
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.agent._bridge.util import (
    default_code_execution_providers,
    internal_web_search_providers,
)
from inspect_ai.model import ModelOutput, StopDetails, get_model


async def _client_stop_reasons(details: StopDetails | None) -> dict[str, Any]:
    """The stop reason in each wire format for an `unknown` stop with `details`."""
    output = ModelOutput.from_content(
        "mockllm/model", '{"next": ', stop_reason="unknown", stop_details=details
    )

    def bridge() -> AgentBridge:
        model = get_model("mockllm/model", custom_outputs=[output])
        return AgentBridge(AgentState(messages=[]), model_aliases={"scaffold": model})

    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    anthropic = await inspect_anthropic_api_request(
        {"model": "scaffold", "max_tokens": 32, "messages": messages},
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge(),
    )
    completion = await inspect_completions_api_request(
        {"model": "scaffold", "messages": messages}, None, bridge()
    )
    response = await inspect_responses_api_request(
        {"model": "scaffold", "input": messages},
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge(),
    )
    google = await inspect_google_api_request(
        {
            "model": "scaffold",
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        },
        None,
        None,
        bridge(),
    )
    incomplete = response.incomplete_details
    return {
        "anthropic": anthropic.stop_reason,
        "completions": completion.choices[0].finish_reason,
        "responses": incomplete.reason if incomplete else None,
        "google": google["candidates"][0]["finishReason"],
    }


@pytest.mark.parametrize(
    "details,expected",
    [
        (
            StopDetails(type="schema_enforcement_failed"),
            {
                "anthropic": "schema_enforcement_failed",
                "completions": "length",
                "responses": "max_output_tokens",
                "google": "MAX_TOKENS",
            },
        ),
        (
            None,
            {
                "anthropic": "end_turn",
                "completions": "stop",
                "responses": None,
                "google": "STOP",
            },
        ),
    ],
    ids=["schema_enforcement_failed", "other_unknown"],
)
async def test_bridge_stop_reason(
    details: StopDetails | None, expected: dict[str, Any]
) -> None:
    assert await _client_stop_reasons(details) == expected
