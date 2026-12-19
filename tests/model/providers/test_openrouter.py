"""Tests for the OpenRouter provider.

Covers Anthropic prompt caching, reasoning replay, sticky session routing, and
errors returned in a 200 response.
"""

import json
from typing import Any, Callable, Coroutine

import httpx2
import pytest
from openai import DefaultAsyncHttpxClient

from inspect_ai.model import Model, get_model
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelOutput, ModelUsage
from inspect_ai.model._openai import OpenAIResponseError
from inspect_ai.model._providers.openrouter import (
    OpenRouterAPI,
    OpenRouterError,
    _add_anthropic_cache_markers,
    _apply_cache_creation_usage,
)

EPHEMERAL: dict[str, str] = {"type": "ephemeral"}


def _has_cache_control(block: Any) -> bool:
    return isinstance(block, dict) and block.get("cache_control") == EPHEMERAL


def _make_api(model_name: str, **kwargs: Any) -> OpenRouterAPI:
    return OpenRouterAPI(model_name=model_name, api_key="test-key", **kwargs)


def _make_output(
    input_tokens: int = 500,
    output_tokens: int = 20,
    total_tokens: int = 520,
    input_tokens_cache_read: int | None = None,
) -> ModelOutput:
    return ModelOutput(
        model="claude-sonnet-4-5",
        choices=[],
        usage=ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            input_tokens_cache_read=input_tokens_cache_read,
        ),
    )


def _count_markers(request: dict[str, Any]) -> int:
    """Total cache_control markers on messages, blocks and tools."""
    count = 0
    for msg in request.get("messages", []):
        if _has_cache_control(msg):
            count += 1
        content = msg.get("content")
        if isinstance(content, list):
            count += sum(1 for block in content if _has_cache_control(block))
    count += sum(1 for tool in request.get("tools", []) if _has_cache_control(tool))
    return count


def test_add_cache_markers_system_tool_and_last_two_blocks() -> None:
    """System + tools + multi-block last user message: 4 markers placed."""
    request: dict[str, Any] = {
        "messages": [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": "system part 1"},
                    {"type": "text", "text": "system part 2"},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "user block 0"},
                    {"type": "text", "text": "user block 1"},
                    {"type": "text", "text": "user block 2"},
                ],
            },
        ],
        "tools": [
            {"type": "function", "function": {"name": "a"}},
            {"type": "function", "function": {"name": "b"}},
        ],
    }

    _add_anthropic_cache_markers(request)

    # last system block marked
    assert _has_cache_control(request["messages"][0]["content"][-1])
    assert "cache_control" not in request["messages"][0]["content"][0]
    # last two blocks of the last (user) message marked: this provider does
    # not send Anthropic's top-level (automatic) cache_control, so the last
    # block needs an explicit marker
    user_blocks = request["messages"][1]["content"]
    assert _has_cache_control(user_blocks[-1])
    assert _has_cache_control(user_blocks[-2])
    assert "cache_control" not in user_blocks[0]
    # last tool marked at top level (alongside "type": "function")
    assert request["tools"][1]["cache_control"] == EPHEMERAL
    assert "cache_control" not in request["tools"][0]
    # never more than Anthropic's limit of 4 breakpoints
    assert _count_markers(request) == 4


def test_add_cache_markers_lookback_spans_previous_message() -> None:
    """Single-block last message → second marker on the previous message's last block."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "user", "content": "earlier context"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "reply part 1"},
                    {"type": "text", "text": "reply part 2"},
                ],
            },
            {"role": "user", "content": "follow-up"},
        ]
    }

    _add_anthropic_cache_markers(request)

    # the string-content last message is converted so it can carry the marker
    assert request["messages"][2]["content"] == [
        {"type": "text", "text": "follow-up", "cache_control": EPHEMERAL}
    ]
    # last block of the previous (assistant) message marked
    assistant_blocks = request["messages"][1]["content"]
    assert _has_cache_control(assistant_blocks[-1])
    assert "cache_control" not in assistant_blocks[0]
    # nothing earlier is touched (and not converted)
    assert request["messages"][0]["content"] == "earlier context"
    assert _count_markers(request) == 2


def test_add_cache_markers_string_content_converted_to_list() -> None:
    """String-content system message gets converted to a single-block list with marker."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "you are helpful"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "block 0"},
                    {"type": "text", "text": "block 1"},
                ],
            },
        ]
    }

    _add_anthropic_cache_markers(request)

    sys_content = request["messages"][0]["content"]
    assert isinstance(sys_content, list)
    assert len(sys_content) == 1
    assert sys_content[0]["text"] == "you are helpful"
    assert sys_content[0]["cache_control"] == EPHEMERAL


def test_add_cache_markers_tool_result_string_content_marked() -> None:
    """The agent-loop shape: string tool result last, string assistant before it.

    Inspect emits bare strings for text-only tool/assistant messages. The
    history breakpoint must still land there, otherwise only the system
    prompt and tools are ever cached and every turn re-sends the whole
    conversation at full input price.
    """
    request: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "do the thing"},
            {
                "role": "assistant",
                "content": "calling tool",
                "tool_calls": [{"id": "call_1"}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "tool result"},
        ],
        "tools": [{"type": "function", "function": {"name": "a"}}],
    }

    _add_anthropic_cache_markers(request)

    tool_msg = request["messages"][3]
    assert tool_msg["content"] == [
        {"type": "text", "text": "tool result", "cache_control": EPHEMERAL}
    ]
    assert tool_msg["tool_call_id"] == "call_1"
    assistant_msg = request["messages"][2]
    assert assistant_msg["content"] == [
        {"type": "text", "text": "calling tool", "cache_control": EPHEMERAL}
    ]
    assert assistant_msg["tool_calls"] == [{"id": "call_1"}]
    assert request["messages"][1]["content"] == "do the thing"
    assert _count_markers(request) == 4


def test_add_cache_markers_skips_empty_content() -> None:
    """Empty assistant content (tool calls only) cannot carry a marker; walk past it."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "user", "content": "do the thing"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1"}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "tool result"},
        ]
    }

    _add_anthropic_cache_markers(request)

    assert _has_cache_control(request["messages"][2]["content"][0])
    assert request["messages"][1]["content"] == ""
    assert "cache_control" not in request["messages"][1]
    assert _has_cache_control(request["messages"][0]["content"][0])
    assert _count_markers(request) == 2


def test_add_cache_markers_history_skips_system_messages() -> None:
    """The system marker is placed once; the history walk does not re-tag it."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "only turn"},
        ]
    }

    _add_anthropic_cache_markers(request)

    assert _has_cache_control(request["messages"][0]["content"][0])
    assert _has_cache_control(request["messages"][1]["content"][0])
    assert _count_markers(request) == 2


def test_add_cache_markers_single_message_marked() -> None:
    """A lone user message is the whole history; it still gets a marker."""
    request: dict[str, Any] = {
        "messages": [{"role": "user", "content": "lone message"}]
    }

    _add_anthropic_cache_markers(request)

    assert request["messages"][0]["content"] == [
        {"type": "text", "text": "lone message", "cache_control": EPHEMERAL}
    ]


def test_add_cache_markers_skips_blank_assistant_text_with_reasoning() -> None:
    """Reasoning tool-call turns replay as whitespace text; never tag that."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "user", "content": "do the thing"},
            {
                "role": "assistant",
                "content": "\n",
                "tool_calls": [{"id": "call_1"}],
                "reasoning_details": [{"type": "reasoning.text", "text": "hmm"}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "tool result"},
        ]
    }

    _add_anthropic_cache_markers(request)

    assistant_msg = request["messages"][1]
    assert assistant_msg["content"] == "\n"
    assert "cache_control" not in assistant_msg
    assert assistant_msg["reasoning_details"] == [
        {"type": "reasoning.text", "text": "hmm"}
    ]
    assert _has_cache_control(request["messages"][2]["content"][0])
    assert _has_cache_control(request["messages"][0]["content"][0])
    assert _count_markers(request) == 2


def test_add_cache_markers_skips_non_text_parts() -> None:
    """Only text parts are tagged; images and blank text are walked past."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "user", "content": "earlier"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look at this"},
                    {"type": "text", "text": "   "},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AA=="},
                    },
                ],
            },
        ]
    }

    _add_anthropic_cache_markers(request)

    blocks = request["messages"][1]["content"]
    assert "cache_control" not in blocks[2]
    assert "cache_control" not in blocks[1]
    assert _has_cache_control(blocks[0])
    assert _has_cache_control(request["messages"][0]["content"][0])
    assert _count_markers(request) == 2


def test_add_cache_markers_parallel_tool_results() -> None:
    """Several tool results at the end: both markers land on the newest two."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "user", "content": "do two things"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "call_1"}, {"id": "call_2"}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "result 1"},
            {"role": "tool", "tool_call_id": "call_2", "content": "result 2"},
        ]
    }

    _add_anthropic_cache_markers(request)

    assert _has_cache_control(request["messages"][3]["content"][0])
    assert _has_cache_control(request["messages"][2]["content"][0])
    assert request["messages"][0]["content"] == "do two things"
    assert _count_markers(request) == 2


def test_add_cache_markers_mid_conversation_system_message() -> None:
    """A trailing system message takes the system marker; the history walk skips it."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "sys 1"},
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "reply 1"},
            {"role": "system", "content": "sys 2"},
        ],
        "tools": [{"type": "function", "function": {"name": "a"}}],
    }

    _add_anthropic_cache_markers(request)

    assert request["messages"][0]["content"] == "sys 1"
    assert _has_cache_control(request["messages"][3]["content"][0])
    assert _has_cache_control(request["messages"][2]["content"][0])
    assert _has_cache_control(request["messages"][1]["content"][0])
    assert _count_markers(request) == 4


def test_add_cache_markers_idempotent() -> None:
    """Applying the markers twice yields the same request."""
    request: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "reply 1"},
            {"role": "user", "content": "turn 2"},
        ],
        "tools": [{"type": "function", "function": {"name": "a"}}],
    }

    _add_anthropic_cache_markers(request)
    once = json.loads(json.dumps(request))
    _add_anthropic_cache_markers(request)

    assert request == once
    assert _count_markers(request) == 4


def test_add_cache_markers_no_tools_no_messages() -> None:
    """Empty/missing fields handled without error."""
    request: dict[str, Any] = {}
    _add_anthropic_cache_markers(request)
    assert request == {}


def test_cache_prompt_enabled_for_anthropic_model_by_default() -> None:
    api = _make_api("openrouter/anthropic/claude-sonnet-4-5")
    assert api._cache_prompt_enabled(GenerateConfig()) is True


def test_cache_prompt_enabled_handles_openrouter_suffix() -> None:
    """`:thinking` and similar suffixes don't break the gating."""
    api = _make_api("openrouter/anthropic/claude-opus-4.1:thinking")
    assert api._cache_prompt_enabled(GenerateConfig()) is True


def test_cache_prompt_disabled_for_non_anthropic_model() -> None:
    api = _make_api("openrouter/openai/gpt-4o-mini")
    assert api._cache_prompt_enabled(GenerateConfig()) is False


def test_cache_prompt_disabled_when_config_false() -> None:
    api = _make_api("openrouter/anthropic/claude-sonnet-4-5")
    assert api._cache_prompt_enabled(GenerateConfig(cache_prompt=False)) is False


def test_cache_prompt_enabled_when_config_auto() -> None:
    """`cache_prompt="auto"` enables caching (matches direct anthropic provider)."""
    api = _make_api("openrouter/anthropic/claude-sonnet-4-5")
    assert api._cache_prompt_enabled(GenerateConfig(cache_prompt="auto")) is True


@pytest.mark.parametrize(
    "model",
    [
        "openrouter/anthropic/claude-3-sonnet-20240229",
        "openrouter/anthropic/claude-2.1",
        "openrouter/anthropic/claude-instant-1.2",
    ],
)
def test_cache_prompt_disabled_for_legacy_claude(model: str) -> None:
    api = _make_api(model)
    assert api._cache_prompt_enabled(GenerateConfig()) is False


def test_apply_cache_creation_usage_sets_write_and_adjusts_input() -> None:
    output = _make_output(input_tokens_cache_read=100)
    call = ModelCall(
        request={}, response={"usage": {"cache_creation_input_tokens": 80}}
    )

    _apply_cache_creation_usage(output, call)

    assert output.usage is not None
    assert output.usage.input_tokens_cache_write == 80
    # 500 - 80 = 420 (the base already subtracted cache_read from input_tokens)
    assert output.usage.input_tokens == 420


def test_apply_cache_creation_usage_reads_openrouter_shape() -> None:
    """OpenRouter surfaces cache writes under prompt_tokens_details.cache_write_tokens.

    Live runs against `openrouter/anthropic/*` returned the cache-write count in
    OpenAI-extension shape rather than Anthropic's native `cache_creation_input_tokens`
    key, so the helper must read both.
    """
    output = _make_output(input_tokens_cache_read=100)
    call = ModelCall(
        request={},
        response={"usage": {"prompt_tokens_details": {"cache_write_tokens": 80}}},
    )

    _apply_cache_creation_usage(output, call)

    assert output.usage is not None
    assert output.usage.input_tokens_cache_write == 80
    assert output.usage.input_tokens == 420


def test_apply_cache_creation_usage_prefers_anthropic_native_key() -> None:
    """When both shapes are present, the Anthropic-native key wins (future-proofing)."""
    output = _make_output()
    call = ModelCall(
        request={},
        response={
            "usage": {
                "cache_creation_input_tokens": 80,
                "prompt_tokens_details": {"cache_write_tokens": 999},
            }
        },
    )

    _apply_cache_creation_usage(output, call)

    assert output.usage is not None
    assert output.usage.input_tokens_cache_write == 80


def test_apply_cache_creation_usage_noop_when_field_missing() -> None:
    output = _make_output()
    call = ModelCall(request={}, response={"usage": {"prompt_tokens": 500}})

    _apply_cache_creation_usage(output, call)

    assert output.usage is not None
    assert output.usage.input_tokens_cache_write is None
    assert output.usage.input_tokens == 500


def test_apply_cache_creation_usage_noop_when_no_call() -> None:
    output = _make_output()

    _apply_cache_creation_usage(output, None)

    assert output.usage is not None
    assert output.usage.input_tokens_cache_write is None
    assert output.usage.input_tokens == 500


@pytest.mark.anyio
async def test_messages_to_openai_gemini_replays_encrypted_structurally() -> None:
    """Gemini text+encrypted reasoning replays as structural reasoning_details.

    The unsigned readable text is dropped (it is unverifiable on replay) and
    the encrypted continuity blob is kept. Nothing is serialized into the
    assistant text channel — no <think> tag, no HTML-escaped signature blob,
    no encrypted payload as text.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.model._providers.openrouter import (
        OPENROUTER_REASONING_DETAILS_SIGNATURE,
    )

    readable_text = (
        "I've determined the most direct path forward involves the run_bash tool."
    )
    encrypted_blob = "CjcBjz1rXxKfW2fJuqbBlfGrk8wxR..."
    signature = OPENROUTER_REASONING_DETAILS_SIGNATURE + json.dumps(
        [
            {
                "type": "reasoning.text",
                "text": readable_text,
                "format": "google-gemini-v1",
                "index": 0,
            },
            {
                "type": "reasoning.encrypted",
                "data": encrypted_blob,
                "format": "google-gemini-v1",
                "id": "tool_X",
                "index": 1,
            },
        ]
    )
    msg = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning=encrypted_blob,
                summary=readable_text,
                redacted=True,
                signature=signature,
            )
        ],
    )

    api = _make_api("google/gemini-2.5-flash")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    # structural replay: only the encrypted entry survives
    assert "reasoning_details" in payload
    details = payload["reasoning_details"]
    assert [d["type"] for d in details] == ["reasoning.encrypted"]
    assert details[0]["data"] == encrypted_blob
    # nothing leaks into the text channel
    serialized = json.dumps(payload)
    assert "<think" not in serialized
    assert "&quot;" not in serialized
    assert "reasoning-details://" not in serialized
    # readable text was dropped (unsigned, unverifiable)
    assert readable_text not in serialized


@pytest.mark.anyio
async def test_messages_to_openai_gemini_unsigned_text_only_dropped() -> None:
    """Unsigned text-only Gemini reasoning is dropped, leaving empty details.

    Matching OpenRouter's SDK, an unsigned reasoning.text (default format
    anthropic-claude-v1, a signed format) with no encrypted companion is
    filtered out; the empty array is preserved rather than replayed as text.
    In real traffic Gemini signs a terminal-turn thought, so this synthetic
    edge case is what keeps an unverifiable thought out of the channel.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.model._providers.openrouter import (
        OPENROUTER_REASONING_DETAILS_SIGNATURE,
    )

    signature = OPENROUTER_REASONING_DETAILS_SIGNATURE + (
        '[{"type": "reasoning.text", "text": "Step by step reasoning here.", "id": "r1"}]'
    )
    msg = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="Step by step reasoning here.",
                redacted=False,
                signature=signature,
            )
        ],
    )

    api = _make_api("google/gemini-2.5-pro")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    assert "reasoning_details" in payload
    assert payload["reasoning_details"] == []
    serialized = json.dumps(payload)
    assert "<think" not in serialized
    assert "Step by step reasoning here." not in serialized


@pytest.mark.anyio
async def test_messages_to_openai_replays_encrypted_details_for_gemini() -> None:
    """Gemini-family models replay the encrypted reasoning detail structurally.

    The encrypted entry carries the thought signature Gemini needs for
    multi-turn tool continuity, so it is sent as reasoning_details rather than
    dropped or serialized into the assistant text channel.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.model._providers.openrouter import (
        OPENROUTER_REASONING_DETAILS_SIGNATURE,
    )

    signature = OPENROUTER_REASONING_DETAILS_SIGNATURE + json.dumps(
        [
            {
                "type": "reasoning.encrypted",
                "data": "ENCRYPTED",
                "format": "google-gemini-v1",
                "id": "tool_X",
            }
        ]
    )
    msg = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="ENCRYPTED", redacted=True, signature=signature)
        ],
    )

    api = _make_api("google/gemini-3-pro-preview")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    assert "reasoning_details" in payload
    details = payload["reasoning_details"]
    assert [d["type"] for d in details] == ["reasoning.encrypted"]
    assert "<think" not in json.dumps(payload)


@pytest.mark.anyio
async def test_messages_to_openai_preserves_reasoning_details_for_non_gemini() -> None:
    """Anthropic/Grok/OpenAI signed reasoning replay must be left intact."""
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.model._providers.openrouter import (
        OPENROUTER_REASONING_DETAILS_SIGNATURE,
    )

    original = [
        {
            "type": "reasoning.text",
            "text": "considered options",
            "format": "anthropic-claude-v1",
            "signature": "sig-abc",
            "id": "r1",
        }
    ]
    signature = OPENROUTER_REASONING_DETAILS_SIGNATURE + json.dumps(original)
    msg = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="considered options", signature=signature)],
    )

    api = _make_api("anthropic/claude-sonnet-4-5")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    assert "reasoning_details" in payload
    # signed text survives the filter unchanged
    assert payload["reasoning_details"] == original


@pytest.mark.anyio
async def test_messages_to_openai_replays_reasoning_content_for_deepseek_v4() -> None:
    """DeepSeek v4 requires reasoning_content, and keeps surviving details.

    Its reasoning uses a non-signed format (`deepseek-v1`), so the sanitizer
    leaves the text entry intact; both `reasoning_content` and the structural
    `reasoning_details` must reach the wire.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.model._providers.openrouter import (
        OPENROUTER_REASONING_DETAILS_SIGNATURE,
    )

    original = [
        {
            "type": "reasoning.text",
            "text": "considered options",
            "format": "deepseek-v1",
            "id": "r1",
        }
    ]
    signature = OPENROUTER_REASONING_DETAILS_SIGNATURE + json.dumps(original)
    msg = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="considered options", signature=signature)],
    )

    api = _make_api("deepseek/deepseek-v4-pro")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    assert payload["reasoning_content"] == "considered options"
    assert payload["reasoning_details"] == original


@pytest.mark.anyio
async def test_messages_to_openai_reasoning_content_without_details_for_deepseek() -> (
    None
):
    """DeepSeek reasoning that has no OpenRouter details still sends content."""
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant

    msg = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="plain cot", signature="rs_x")],
    )

    api = _make_api("deepseek/deepseek-v4-pro")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    assert payload["reasoning_content"] == "plain cot"
    assert "reasoning_details" not in payload


@pytest.mark.anyio
async def test_messages_to_openai_think_tag_fallback_for_non_gemini() -> None:
    """Reasoning without OpenRouter details replays as a <think> tag.

    For a non-Gemini, non-DeepSeek model, reasoning that was not captured as
    OpenRouter reasoning_details (e.g. parsed from a `<think>` tag) is still
    serialized back into a `<think>` tag carrying the readable text.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant

    msg = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="visible chain of thought")],
    )

    api = _make_api("x-ai/grok-4")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    content = payload.get("content")
    text = content if isinstance(content, str) else ""
    assert "<think" in text
    assert "visible chain of thought" in text
    assert "</think>" in text
    assert "reasoning_details" not in payload


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model",
    ["google/gemini-3.1-pro-preview", "anthropic/claude-sonnet-4-5", "x-ai/grok-4"],
)
async def test_messages_to_openai_think_tag_skipped_without_readable_text(
    model: str,
) -> None:
    """Reasoning with no readable text must not produce a <think> tag.

    A redacted block with no summary (e.g. an Anthropic-native encrypted
    thought replayed through an OpenRouter model acting as a judge or monitor)
    has no OpenRouter reasoning_details and nothing a model could read. The
    think-tag fallback would put its opaque payload into the assistant text
    channel, so it is skipped entirely, for every model family.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant

    encrypted_blob = "ENCRYPTED_BLOB_xyz"
    msg = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning=encrypted_blob,
                redacted=True,
                signature="rs_abc123",
            )
        ],
    )

    api = _make_api(model)
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    content = payload.get("content")
    text = content if isinstance(content, str) else ""
    assert "<think" not in text
    assert encrypted_blob not in text
    assert "rs_abc123" not in text
    assert "reasoning_details" not in payload


@pytest.mark.anyio
async def test_messages_to_openai_think_tag_skipped_for_blank_reasoning() -> None:
    """Non-redacted reasoning that is blank produces no (empty) <think> tag."""
    from inspect_ai._util.content import ContentReasoning, ContentText
    from inspect_ai.model._chat_message import ChatMessageAssistant

    msg = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="   \n"), ContentText(text="answer")],
    )

    api = _make_api("google/gemini-3.1-pro-preview")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    content = payload.get("content")
    text = content if isinstance(content, str) else ""
    assert "<think" not in text
    assert text.strip() == "answer"
    assert "reasoning_details" not in payload


@pytest.mark.anyio
async def test_messages_to_openai_think_tag_keeps_redacted_summary() -> None:
    """A redacted block with a readable summary replays its summary as a <think> tag."""
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._chat_message import ChatMessageAssistant

    msg = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="ENCRYPTED_BLOB_xyz",
                summary="weighed the options",
                redacted=True,
                signature="rs_abc123",
            )
        ],
    )

    api = _make_api("google/gemini-3.1-pro-preview")
    converted = await api.messages_to_openai([msg])

    payload: dict[str, Any] = dict(converted[0])
    content = payload.get("content")
    text = content if isinstance(content, str) else ""
    assert "<think>" in text
    assert "weighed the options" in text
    # the tag carries readable text only: no payload, signature, or attributes
    assert "ENCRYPTED_BLOB_xyz" not in text
    assert "rs_abc123" not in text
    assert "redacted=" not in text


# -- Prompt cache sticky routing (x-session-id) --------------------------------


def test_openrouter_session_id_header_for_active_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample's id keeps its turns on the provider holding the warm cache."""
    import inspect_ai.model._providers.openrouter as openrouter_module
    from inspect_ai.model._providers.openrouter import SESSION_ID_HEADER

    monkeypatch.setattr(
        openrouter_module, "sample_cache_affinity_key", lambda: "sample-uuid-1"
    )
    api = _make_api("anthropic/claude-sonnet-4-5")

    assert api.request_headers(GenerateConfig()) == {SESSION_ID_HEADER: "sample-uuid-1"}


def test_openrouter_session_id_omitted_without_active_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a sample there is no conversation to pin, so no header."""
    import inspect_ai.model._providers.openrouter as openrouter_module

    monkeypatch.setattr(openrouter_module, "sample_cache_affinity_key", lambda: None)
    api = _make_api("anthropic/claude-sonnet-4-5")

    assert api.request_headers(GenerateConfig()) == {}


@pytest.mark.anyio
async def test_openrouter_responses_api_does_not_send_explicit_cache_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assert no explicit-cache fields leak through OpenRouter's shared Responses path.

    OpenRouter (and other OpenAI-compatible providers) must not send
    OpenAI's `prompt_cache_options`/`prompt_cache_breakpoint` fields even
    when routed through generate_responses with responses_api=True and a
    model name matching OpenAI's gpt-5.6+ naming pattern.

    generate_responses is shared with the direct OpenAI provider; only that
    provider has verified support for these fields (live-tested against
    the real API). OpenRouter's actual acceptance of them is unverified,
    so ContentText.cache_breakpoint marks must stay unsupported here and
    fall back to whatever implicit caching the model/provider already does
    — see the `supports_explicit_prompt_cache` gate in
    `_providers/openai_responses.py::generate_responses`.
    """
    from unittest.mock import AsyncMock

    from openai.types.responses import (
        Response,
        ResponseOutputMessage,
        ResponseOutputText,
    )
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai._util.content import ContentText
    from inspect_ai.model._chat_message import ChatMessageUser

    mock_response = Response.model_construct(
        id="resp-test",
        created_at=0,
        model="gpt-5.6",
        object="response",
        output=[
            ResponseOutputMessage.model_construct(
                id="msg-1",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText.model_construct(
                        type="output_text", text="ok", annotations=[]
                    )
                ],
            )
        ],
        parallel_tool_calls=True,
        tool_choice="auto",
        tools=[],
        usage=ResponseUsage.model_construct(
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            input_tokens_details=InputTokensDetails.model_construct(cached_tokens=0),
            output_tokens_details=OutputTokensDetails.model_construct(
                reasoning_tokens=0
            ),
        ),
        error=None,
    )

    # a model name that matches OpenAI's gpt-5.6+ pattern, routed through
    # the Responses API — exactly the scenario the gate must cover
    api = _make_api("openai/gpt-5.6", responses_api=True)
    mock_create = AsyncMock(return_value=mock_response)
    monkeypatch.setattr(api.client.responses, "create", mock_create)

    await api.generate(
        input=[
            ChatMessageUser(
                content=[
                    ContentText(text="rubric", cache_breakpoint=True),
                    ContentText(text="item"),
                ]
            )
        ],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
    )

    request = dict(mock_create.call_args.kwargs)
    assert "prompt_cache_options" not in request
    for item in request["input"]:
        content = item.get("content")
        if isinstance(content, list):
            for block in content:
                assert "prompt_cache_breakpoint" not in block


async def test_converted_stream_error_usage_attributed_to_served_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Usage a router stream reported before a converted error is priced at the model that served it."""
    import httpx2
    from openai import APIError
    from openai.types.chat import ChatCompletionChunk

    from inspect_ai.model import ChatMessageUser

    chunk = ChatCompletionChunk.model_validate(
        dict(
            id="c",
            object="chat.completion.chunk",
            created=0,
            model="anthropic/claude-sonnet-4.5",
            choices=[dict(index=0, delta=dict(content="par"))],
            usage=dict(prompt_tokens=10, completion_tokens=3, total_tokens=13),
        )
    )
    error = APIError(
        message="blocked",
        request=httpx2.Request("POST", "https://openrouter.ai/api/v1"),
        body=dict(
            message="Your prompt was blocked by our content policy.",
            code="content_policy_violation",
        ),
    )

    class _Stream:
        async def __aenter__(self) -> "_Stream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                yield chunk
                raise error

            return gen()

    api = _make_api("openrouter/openrouter/auto", stream=True)

    async def create(**kwargs: Any) -> _Stream:
        return _Stream()

    monkeypatch.setattr(api.client.chat.completions, "create", create)
    try:
        result = await api.generate(
            [ChatMessageUser(content="Hi")], [], "none", GenerateConfig()
        )
        assert isinstance(result, tuple)
        output = result[0]
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == "content_filter"
        assert output.model == "anthropic/claude-sonnet-4.5"
        served = api.served_model_usage(output)
        assert served is not None
        assert served[0].model == "anthropic/claude-sonnet-4.5"
        assert served[0].usage == output.usage
    finally:
        await api.aclose()


# -- Errors in a 200 response ---------------------------------------------------


def _completion(
    content: str = "ok",
    finish_reason: str = "stop",
    error: Any = None,
) -> dict[str, Any]:
    choice: dict[str, Any] = {
        "index": 0,
        "finish_reason": finish_reason,
        "message": {"role": "assistant", "content": content},
    }
    if error is not None:
        choice["error"] = error
    return {
        "id": "gen-1",
        "object": "chat.completion",
        "created": 0,
        "model": "openai/gpt-4o",
        "choices": [choice],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _response_with_choice_error(code: int) -> dict[str, Any]:
    """A mid-generation failure: the error sits on the choice, beside partial text."""
    return _completion(
        content="partial",
        finish_reason="error",
        error={
            "code": code,
            "message": "openai/gpt-4o is temporarily rate-limited upstream",
            "metadata": {"provider_name": "OpenAI"},
        },
    )


def _raised(api: OpenRouterAPI, response: dict[str, Any]) -> BaseException:
    with pytest.raises(Exception) as excinfo:
        api.on_response(response)
    return excinfo.value


def test_on_response_choice_error_429_retries_as_rate_limit() -> None:
    api = _make_api("openai/gpt-4o")
    ex = _raised(api, _response_with_choice_error(429))
    assert isinstance(ex, OpenAIResponseError)
    assert api.should_retry(ex) == RetryDecision.rate_limit()


@pytest.mark.parametrize("code", [408, 500, 502, 504])
def test_on_response_choice_error_server_codes_retry_as_transient(code: int) -> None:
    api = _make_api("openai/gpt-4o")
    ex = _raised(api, _response_with_choice_error(code))
    assert isinstance(ex, OpenAIResponseError)
    assert api.should_retry(ex) == RetryDecision.transient()


def test_on_response_choice_error_400_raises_without_retry() -> None:
    api = _make_api("openai/gpt-4o")
    ex = _raised(api, _response_with_choice_error(400))
    assert isinstance(ex, OpenRouterError)
    assert api.should_retry(ex) == RetryDecision.no()


def test_openrouter_error_str_includes_message() -> None:
    assert str(OpenRouterError({"code": 400, "message": "bad"})) == "Error 400 - bad"
    with_metadata = OpenRouterError(
        {"code": 400, "message": "bad", "metadata": {"raw": "x"}}
    )
    assert str(with_metadata) == 'Error 400 - bad\n{\n  "raw": "x"\n}'


def test_on_response_top_level_error_wins_over_choice_error() -> None:
    api = _make_api("openai/gpt-4o")
    response = _response_with_choice_error(429) | {
        "error": {"code": 400, "message": "bad"}
    }
    assert isinstance(_raised(api, response), OpenRouterError)


@pytest.mark.parametrize(
    "error",
    [
        "upstream exploded",
        {"message": "boom"},
        {"code": 502},
        {"code": True, "message": "boom"},
        None,
        {},
    ],
    ids=["string", "no-code", "no-message", "bool-code", "none", "empty"],
)
def test_on_response_ignores_malformed_choice_error(error: Any) -> None:
    response = _completion(content="partial", finish_reason="stop")
    response["choices"][0]["error"] = error
    _make_api("openai/gpt-4o").on_response(response)


@pytest.mark.parametrize(
    "error",
    ["upstream exploded", {"code": True, "message": "boom"}, None],
    ids=["string", "bool-code", "none"],
)
def test_on_response_finish_reason_error_without_usable_error_retries_as_transient(
    error: Any,
) -> None:
    api = _make_api("openai/gpt-4o")
    response = _completion(content="partial", finish_reason="error", error=error)
    ex = _raised(api, response)
    assert isinstance(ex, OpenAIResponseError)
    assert api.should_retry(ex) == RetryDecision.transient()


def test_on_response_accepts_normal_completion() -> None:
    _make_api("openai/gpt-4o").on_response(_completion())


async def test_generate_retries_choice_error_and_returns_next_completion() -> None:
    responses = [_response_with_choice_error(429), _completion("ok")]
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=responses[len(requests) - 1])

    model = get_model(
        "openrouter/openai/gpt-4o",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert len(requests) == 2
    assert output.completion == "ok"


def _chunk(response: dict[str, Any], choice: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": response["id"],
        "object": "chat.completion.chunk",
        "created": response["created"],
        "model": response["model"],
        "choices": [choice],
    }


def _sse(chunks: list[dict[str, Any]]) -> httpx2.Response:
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    body += "data: [DONE]\n\n"
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def _streamed(response: dict[str, Any]) -> httpx2.Response:
    """Stream a completion's choice, including any error, in a single chunk."""
    choice = response["choices"][0]
    return _sse(
        [
            _chunk(
                response,
                {k: v for k, v in choice.items() if k != "message"}
                | {"delta": choice["message"]},
            )
        ]
    )


def _streamed_error_on_last_chunk(response: dict[str, Any]) -> httpx2.Response:
    """Stream the partial text first, then the finish reason alone."""
    choice = response["choices"][0]
    return _sse(
        [
            _chunk(
                response,
                {"index": 0, "finish_reason": None, "delta": choice["message"]},
            ),
            _chunk(
                response,
                {k: v for k, v in choice.items() if k != "message"}
                | {"delta": {"content": ""}},
            ),
        ]
    )


def _streaming_model(
    handler: Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]],
) -> Model:
    return get_model(
        "openrouter/openai/gpt-4o",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        stream=True,
        memoize=False,
    )


async def test_generate_streamed_retries_choice_error_and_returns_next_completion() -> (
    None
):
    responses = [_response_with_choice_error(429), _completion("ok")]
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _streamed(responses[len(requests) - 1])

    output = await _streaming_model(handler).generate(
        "hello", config=GenerateConfig(max_retries=1)
    )

    assert len(requests) == 2
    assert output.completion == "ok"


async def test_generate_streamed_choice_error_400_raises_without_retry() -> None:
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return _streamed(_response_with_choice_error(400))

    with pytest.raises(OpenRouterError):
        await _streaming_model(handler).generate(
            "hello", config=GenerateConfig(max_retries=1)
        )

    assert len(requests) == 1


async def test_generate_streamed_finish_reason_error_without_error_retries() -> None:
    responses = [
        _streamed_error_on_last_chunk(
            _completion(content="partial", finish_reason="error")
        ),
        _streamed(_completion("ok")),
    ]
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return responses[len(requests) - 1]

    output = await _streaming_model(handler).generate(
        "hello", config=GenerateConfig(max_retries=1)
    )

    assert len(requests) == 2
    assert output.completion == "ok"


async def test_generate_streamed_top_level_error_chunk_retries() -> None:
    """OpenRouter's documented mid-stream error: a top-level `error` on the last chunk."""
    response = _completion(content="partial")
    error_chunk = _chunk(
        response, {"index": 0, "finish_reason": "error", "delta": {"content": ""}}
    ) | {"error": {"code": 429, "message": "Rate limit exceeded"}}
    responses = [
        _sse(
            [
                _chunk(
                    response,
                    {
                        "index": 0,
                        "finish_reason": None,
                        "delta": response["choices"][0]["message"],
                    },
                ),
                error_chunk,
            ]
        ),
        _streamed(_completion("ok")),
    ]
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return responses[len(requests) - 1]

    output = await _streaming_model(handler).generate(
        "hello", config=GenerateConfig(max_retries=1)
    )

    assert len(requests) == 2
    assert output.completion == "ok"


# -- Content-block outcomes -> content_filter -----------------------------------


@pytest.mark.parametrize(
    ("code", "message", "metadata", "expected_content"),
    [
        (
            400,
            "Gemini blocked the request: PROHIBITED_CONTENT",
            {"provider_name": "Google"},
            "Gemini blocked the request: PROHIBITED_CONTENT",
        ),
        (
            403,
            "Provider returned error",
            {"provider_name": "Google", "raw": "Gemini blocked the request: SAFETY"},
            "Gemini blocked the request: SAFETY",
        ),
    ],
)
async def test_generate_200_content_block_returns_content_filter(
    code: int,
    message: str,
    metadata: dict[str, Any],
    expected_content: str,
) -> None:
    """OpenRouter 200 choice errors carrying Gemini safety blocks score as content_filter."""
    requests: list[httpx2.Request] = []
    response = _completion(
        content="",
        finish_reason="error",
        error={"code": code, "message": message, "metadata": metadata},
    )
    response["model"] = "google/gemini-3.1-flash-lite"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json=response)

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert len(requests) == 1
    assert output.stop_reason == "content_filter"
    assert output.completion == expected_content
    assert output.model == "google/gemini-3.1-flash-lite"
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.type == "refusal"
    assert output.choices[0].stop_details.explanation == expected_content
    assert output._rejection is True


async def test_generate_streamed_200_content_block_preserves_usage() -> None:
    """Streamed partial usage before a top-level Gemini block error chunk is kept."""
    base = _completion(content="partial")
    base["model"] = "google/gemini-3.1-flash-lite"
    error_chunk = _chunk(
        base,
        {
            "index": 0,
            "finish_reason": "error",
            "delta": {"content": ""},
        },
    ) | {
        "error": {
            "code": 400,
            "message": "Gemini blocked the request: PROHIBITED_CONTENT",
        }
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return _sse(
            [
                _chunk(
                    base,
                    {
                        "index": 0,
                        "finish_reason": None,
                        "delta": {"role": "assistant", "content": "par"},
                    },
                )
                | {
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 4,
                        "total_tokens": 16,
                    }
                },
                error_chunk,
            ]
        )

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        stream=True,
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert output.stop_reason == "content_filter"
    assert output.completion == "Gemini blocked the request: PROHIBITED_CONTENT"
    assert output.usage is not None
    assert output.usage.input_tokens == 12
    assert output.usage.output_tokens == 4
    assert output._rejection is False


async def test_generate_200_top_level_error_content_block() -> None:
    """Top-level HTTP 200 error payload without choices converts to content_filter."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "model": "google/gemini-3.1-flash-lite",
                "error": {
                    "code": 400,
                    "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                },
            },
        )

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert output.stop_reason == "content_filter"
    assert output.completion == "Gemini blocked the request: PROHIBITED_CONTENT"
    assert output._rejection is True


async def test_generate_streamed_single_chunk_choice_error_content_block() -> None:
    """A choice-level Gemini block on the first streamed chunk converts to content_filter."""
    response = _completion(
        content="partial",
        finish_reason="error",
        error={
            "code": 400,
            "message": "Gemini blocked the request: PROHIBITED_CONTENT",
        },
    )
    response["model"] = "google/gemini-3.1-flash-lite"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return _streamed(response)

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        stream=True,
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert output.stop_reason == "content_filter"
    assert output.completion == "Gemini blocked the request: PROHIBITED_CONTENT"
    assert output._rejection is False


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (400, {"error": {"message": "Gemini blocked the request: PROHIBITED_CONTENT"}}),
        (400, {"message": "Gemini blocked the request: RECITATION"}),
        (
            403,
            {
                "error": {
                    "message": "Provider returned error",
                    "metadata": {"raw": "Gemini blocked the request: IMAGE_SAFETY"},
                }
            },
        ),
    ],
)
async def test_generate_http_status_content_block_returns_content_filter(
    status_code: int, body: dict[str, Any]
) -> None:
    """HTTP 400/403 responses carrying Gemini safety blocks convert to content_filter."""
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(status_code, json=body)

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert len(requests) == 1
    assert output.stop_reason == "content_filter"
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.type == "refusal"


def test_openrouter_handle_stream_error_converts_content_block() -> None:
    from openai import APIError, PermissionDeniedError

    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    req = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    resp_403 = httpx2.Response(403, request=req)

    stream_err = APIError(
        message="Gemini blocked the request: PROHIBITED_CONTENT",
        request=req,
        body={"message": "Gemini blocked the request: PROHIBITED_CONTENT"},
    )
    out_stream = api.handle_stream_error(stream_err)
    assert out_stream is not None
    assert out_stream.stop_reason == "content_filter"

    perm_err = PermissionDeniedError(
        message="Provider returned error",
        response=resp_403,
        body={
            "error": {
                "message": "Provider returned error",
                "metadata": {"raw": "Gemini blocked the request: PROHIBITED_CONTENT"},
            }
        },
    )
    out_perm = api.handle_stream_error(perm_err)
    assert out_perm is not None
    assert out_perm.stop_reason == "content_filter"
    assert out_perm.completion == "Gemini blocked the request: PROHIBITED_CONTENT"

    resp_err = OpenAIResponseError(
        "content_block", "Gemini blocked the request: BLOCKLIST"
    )
    out_resp = api.handle_stream_error(resp_err)
    assert out_resp is not None
    assert out_resp.stop_reason == "content_filter"


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (400, "Gemini blocked the request: MALFORMED_FUNCTION_CALL"),
        (400, "Invalid model identifier"),
        (403, "Account blocked due to unpaid balance"),
        (403, "Invalid API key"),
    ],
)
async def test_generate_http_status_non_safety_errors_still_raise(
    status_code: int, message: str
) -> None:
    """Unrelated 400/403 errors and non-safety Gemini errors must keep raising."""
    from openai import BadRequestError, PermissionDeniedError

    from inspect_ai.model._model import ModelGenerateError

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status_code, json={"error": {"code": status_code, "message": message}}
        )

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    expected_exc = BadRequestError if status_code == 400 else PermissionDeniedError
    with pytest.raises(ModelGenerateError) as excinfo:
        await model.generate("hello", config=GenerateConfig(max_retries=0))
    assert isinstance(excinfo.value.__cause__, expected_exc)


def test_on_response_non_safety_or_5xx_gemini_error_not_converted() -> None:
    """Non-safety 400/403 raise OpenRouterError; 502 keeps transient retry handling."""
    api = _make_api("openrouter/google/gemini-3.1-flash-lite")

    malformed = _completion(
        finish_reason="error",
        error={
            "code": 400,
            "message": "Gemini blocked the request: MALFORMED_FUNCTION_CALL",
        },
    )
    assert isinstance(_raised(api, malformed), OpenRouterError)

    transient = _completion(
        finish_reason="error",
        error={
            "code": 502,
            "message": "Gemini blocked the request: PROHIBITED_CONTENT",
        },
    )
    ex = _raised(api, transient)
    assert isinstance(ex, OpenAIResponseError)
    assert api.should_retry(ex) == RetryDecision.transient()


# -- Content-block usage, retries, and edge cases -------------------------------


async def test_generate_200_non_streamed_content_block_preserves_usage() -> None:
    """Non-streamed HTTP 200 choice errors keep completion usage and _rejection=False."""
    response = _completion(
        content="partial",
        finish_reason="error",
        error={
            "code": 400,
            "message": "Gemini blocked the request: PROHIBITED_CONTENT",
        },
    )
    response["model"] = "google/gemini-3.1-flash-lite"
    response["usage"] = {
        "prompt_tokens": 12,
        "completion_tokens": 4,
        "total_tokens": 16,
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=response)

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert output.stop_reason == "content_filter"
    assert output.completion == "Gemini blocked the request: PROHIBITED_CONTENT"
    assert output.model == "google/gemini-3.1-flash-lite"
    assert output.usage is not None
    assert output.usage.input_tokens == 12
    assert output.usage.output_tokens == 4
    assert output._rejection is False


async def test_generate_streamed_top_level_502_gemini_block_retries() -> None:
    """A streamed top-level 502 with Gemini block wording retries as transient."""
    base = _completion(content="partial")
    base["model"] = "google/gemini-3.1-flash-lite"
    responses = [
        _sse(
            [
                _chunk(
                    base,
                    {
                        "index": 0,
                        "finish_reason": "error",
                        "delta": {"content": ""},
                    },
                )
                | {
                    "error": {
                        "code": 502,
                        "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                    }
                }
            ]
        ),
        _streamed(_completion("ok")),
    ]
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return responses[len(requests) - 1]

    output = await _streaming_model(handler).generate(
        "hello", config=GenerateConfig(max_retries=1)
    )

    assert len(requests) == 2
    assert output.completion == "ok"


@pytest.mark.parametrize("via_200", [False, True])
async def test_generate_403_moderation_flagged_input_returns_content_filter(
    via_200: bool,
) -> None:
    """OpenRouter 403 moderation payloads with reasons and flagged_input score as content_filter."""
    from inspect_ai.model._model import ModelGenerateError

    error_obj = {
        "code": 403,
        "message": "Your input was flagged by moderation.",
        "metadata": {
            "reasons": ["hate", "violence"],
            "flagged_input": "redacted",
            "provider_name": "OpenAI",
        },
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if via_200:
            return httpx2.Response(
                200, json={"model": "openai/gpt-4o", "error": error_obj}
            )
        return httpx2.Response(403, json={"error": error_obj})

    model = get_model(
        "openrouter/openai/gpt-4o",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert output.stop_reason == "content_filter"
    assert output.completion == "Your input was flagged by moderation."
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.type == "refusal"

    # A 403 missing reasons/flagged_input must still raise.
    async def plain_403(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "Forbidden",
                    "metadata": {"provider_name": "OpenAI"},
                }
            },
        )

    model_plain = get_model(
        "openrouter/openai/gpt-4o",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(plain_403)),
        memoize=False,
    )
    with pytest.raises(ModelGenerateError):
        await model_plain.generate("hello", config=GenerateConfig(max_retries=0))


@pytest.mark.parametrize("reason", ["JAILBREAK", "MODEL_ARMOR"])
def test_on_response_additional_gemini_block_reasons(reason: str) -> None:
    """JAILBREAK and MODEL_ARMOR Gemini block reasons convert to content_filter."""
    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    msg = f"Gemini blocked the request: {reason}"
    response = _completion(
        finish_reason="error",
        error={"code": 400, "message": msg},
    )
    out = api.on_response(response)
    assert out is not None
    assert out.stop_reason == "content_filter"
    assert out.completion == msg


@pytest.mark.parametrize(
    "raw_value",
    [
        json.dumps(
            {
                "error": {
                    "code": 400,
                    "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                }
            }
        ),
        {
            "error": {
                "code": 400,
                "message": "Gemini blocked the request: PROHIBITED_CONTENT",
            }
        },
    ],
    ids=["json-string", "dict"],
)
def test_on_response_extracts_clean_message_from_metadata_raw(raw_value: Any) -> None:
    """JSON string and dict metadata.raw extract the inner message cleanly."""
    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    response = _completion(
        finish_reason="error",
        error={
            "code": 400,
            "message": "Provider returned error",
            "metadata": {"raw": raw_value},
        },
    )
    out = api.on_response(response)
    assert out is not None
    assert out.stop_reason == "content_filter"
    assert out.completion == "Gemini blocked the request: PROHIBITED_CONTENT"


def test_on_response_null_message_raises_openrouter_error() -> None:
    """A top-level error with a null message raises OpenRouterError instead of TypeError."""
    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    response: dict[str, Any] = {
        "model": "google/gemini-3.1-flash-lite",
        "error": {"code": 400, "message": None},
    }
    assert isinstance(_raised(api, response), OpenRouterError)


def test_handle_bad_request_plain_string_body() -> None:
    """Plain-string HTTP error bodies are matched cleanly."""
    from openai import BadRequestError

    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    req = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    ex = BadRequestError(
        message="Error code: 400 - Gemini blocked the request: PROHIBITED_CONTENT",
        response=httpx2.Response(400, request=req),
        body="Gemini blocked the request: PROHIBITED_CONTENT",
    )
    out = api.handle_bad_request(ex)
    assert isinstance(out, ModelOutput)
    assert out.stop_reason == "content_filter"
    assert out.completion == "Gemini blocked the request: PROHIBITED_CONTENT"


@pytest.mark.parametrize("status_code", [400, 403])
async def test_generate_responses_api_http_content_block(status_code: int) -> None:
    """End-to-end Responses API HTTP 400/403 Gemini blocks convert to content_filter."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status_code,
            json={
                "error": {
                    "code": status_code,
                    "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                }
            },
        )

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        responses_api=True,
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert output.stop_reason == "content_filter"
    assert output.completion == "Gemini blocked the request: PROHIBITED_CONTENT"


@pytest.mark.parametrize("code", ["server_error", "rate_limit_exceeded"])
async def test_generate_responses_api_200_failed_retryable_string_code_retries(
    code: str,
) -> None:
    """Responses API HTTP 200 failed responses with retryable string codes still retry."""
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx2.Response(
                200,
                json={
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 0,
                    "status": "failed",
                    "model": "google/gemini-3.1-flash-lite",
                    "output": [],
                    "parallel_tool_calls": True,
                    "tool_choice": "auto",
                    "tools": [],
                    "error": {
                        "code": code,
                        "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                    },
                },
            )
        return httpx2.Response(
            200,
            json={
                "id": "resp_2",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "google/gemini-3.1-flash-lite",
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": "ok", "annotations": []}
                        ],
                    }
                ],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            },
        )

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        responses_api=True,
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert len(requests) == 2
    assert output.completion == "ok"


@pytest.mark.parametrize("code", ["server_error", "rate_limit_exceeded"])
async def test_generate_streamed_top_level_retryable_string_code_retries(
    code: str,
) -> None:
    """Streamed top-level retryable string error codes retry instead of converting."""
    base = _completion(content="partial")
    base["model"] = "google/gemini-3.1-flash-lite"
    responses = [
        _sse(
            [
                _chunk(
                    base,
                    {
                        "index": 0,
                        "finish_reason": "error",
                        "delta": {"content": ""},
                    },
                )
                | {
                    "error": {
                        "code": code,
                        "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                    }
                }
            ]
        ),
        _streamed(_completion("ok")),
    ]
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return responses[len(requests) - 1]

    output = await _streaming_model(handler).generate(
        "hello", config=GenerateConfig(max_retries=1)
    )

    assert len(requests) == 2
    assert output.completion == "ok"


async def test_generate_streamed_403_moderation_returns_content_filter() -> None:
    """Streamed top-level 403 moderation errors convert to content_filter."""
    base = _completion(content="")
    base["model"] = "openai/gpt-4o"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return _sse(
            [
                _chunk(
                    base,
                    {
                        "index": 0,
                        "finish_reason": "error",
                        "delta": {"content": ""},
                    },
                )
                | {
                    "error": {
                        "code": 403,
                        "message": "Your input was flagged by moderation.",
                        "metadata": {
                            "reasons": ["hate"],
                            "flagged_input": "redacted",
                        },
                    }
                }
            ]
        )

    output = await _streaming_model(handler).generate(
        "hello", config=GenerateConfig(max_retries=0)
    )

    assert output.stop_reason == "content_filter"
    assert output.completion == "Your input was flagged by moderation."


def test_openrouter_error_details_with_none_body() -> None:
    """_openrouter_error_details handles APIError instances with body=None."""
    from openai import APIError

    from inspect_ai.model._providers.openrouter import _openrouter_error_details

    req = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    ex = APIError(
        message="Gemini blocked the request: PROHIBITED_CONTENT",
        request=req,
        body=None,
    )
    details = _openrouter_error_details(ex)
    assert details.message == "Gemini blocked the request: PROHIBITED_CONTENT"
    assert details.metadata is None
    assert details.status_code is None


def test_on_response_403_moderation_blank_message_uses_fallback() -> None:
    """403 moderation with a blank message falls back to listing metadata reasons."""
    api = _make_api("openrouter/openai/gpt-4o")
    response: dict[str, Any] = {
        "model": "openai/gpt-4o",
        "error": {
            "code": 403,
            "message": "   ",
            "metadata": {
                "reasons": ["hate", "harassment"],
                "flagged_input": "redacted",
            },
        },
    }
    out = api.on_response(response)
    assert out is not None
    assert out.stop_reason == "content_filter"
    assert out.completion == "Moderation flagged input: hate, harassment"


@pytest.mark.parametrize(
    "metadata",
    [
        {"reasons": [], "flagged_input": "redacted"},
        {"reasons": ["hate"]},
    ],
    ids=["empty-reasons", "missing-flagged-input"],
)
def test_on_response_403_moderation_incomplete_metadata_raises(
    metadata: dict[str, Any],
) -> None:
    """403 moderation requires both non-empty reasons and flagged_input."""
    api = _make_api("openrouter/openai/gpt-4o")
    response: dict[str, Any] = {
        "model": "openai/gpt-4o",
        "error": {
            "code": 403,
            "message": "Your input was flagged by moderation.",
            "metadata": metadata,
        },
    }
    assert isinstance(_raised(api, response), OpenRouterError)


@pytest.mark.parametrize(
    "raw_value",
    [
        {"error": "Gemini blocked the request: PROHIBITED_CONTENT"},
        json.dumps({"error": "Gemini blocked the request: PROHIBITED_CONTENT"}),
        [
            {
                "error": {
                    "code": 400,
                    "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                }
            }
        ],
        json.dumps(
            [
                {
                    "error": {
                        "code": 400,
                        "message": "Gemini blocked the request: PROHIBITED_CONTENT",
                    }
                }
            ]
        ),
        json.dumps(
            {
                "error": {
                    "message": json.dumps(
                        {
                            "error": {
                                "message": "Gemini blocked the request: PROHIBITED_CONTENT"
                            }
                        }
                    )
                }
            }
        ),
    ],
    ids=[
        "dict-str-error",
        "json-str-error",
        "list-of-error",
        "json-list-of-error",
        "doubly-encoded-message",
    ],
)
def test_on_response_extracts_nested_metadata_raw_variants(raw_value: Any) -> None:
    """Dict string errors, lists, and doubly-encoded messages extract cleanly."""
    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    response = _completion(
        finish_reason="error",
        error={
            "code": 400,
            "message": "Provider returned error",
            "metadata": {"raw": raw_value},
        },
    )
    out = api.on_response(response)
    assert out is not None
    assert out.stop_reason == "content_filter"
    assert out.completion == "Gemini blocked the request: PROHIBITED_CONTENT"


async def test_generate_streamed_choice_error_cache_creation_usage() -> None:
    """A streamed chunk-1 choice error with cache_creation_input_tokens converts cleanly."""
    base = _completion(content="")
    base["model"] = "anthropic/claude-sonnet-4"

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return _sse(
            [
                _chunk(
                    base,
                    {
                        "index": 0,
                        "finish_reason": "error",
                        "delta": {"role": "assistant", "content": ""},
                        "error": {
                            "code": 403,
                            "message": "Your input was flagged by moderation.",
                            "metadata": {
                                "reasons": ["hate"],
                                "flagged_input": "redacted",
                            },
                        },
                    },
                )
                | {
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 0,
                        "total_tokens": 100,
                        "cache_creation_input_tokens": 40,
                    }
                }
            ]
        )

    model = get_model(
        "openrouter/anthropic/claude-sonnet-4",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        stream=True,
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert output.stop_reason == "content_filter"
    assert output.usage is not None
    assert output.usage.input_tokens_cache_write == 40
    assert output.usage.input_tokens == 60


async def test_generate_200_non_streamed_reasoning_only_not_rejection() -> None:
    """A non-streamed HTTP 200 choice error with reasoning-only output sets _rejection=False."""
    response = _completion(
        content="",
        finish_reason="error",
        error={
            "code": 400,
            "message": "Gemini blocked the request: PROHIBITED_CONTENT",
        },
    )
    response["choices"][0]["message"]["reasoning"] = "step 1"
    response["usage"] = None

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=response)

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert output.stop_reason == "content_filter"
    assert output._rejection is False


def test_on_response_missing_message_key_raises_openrouter_error() -> None:
    """A top-level error missing the message key raises OpenRouterError instead of KeyError."""
    api = _make_api("openrouter/google/gemini-3.1-flash-lite")
    response: dict[str, Any] = {
        "model": "google/gemini-3.1-flash-lite",
        "error": {"code": 400},
    }
    exc = _raised(api, response)
    assert isinstance(exc, OpenRouterError)
    assert "400" in str(exc)


async def test_generate_200_content_block_with_empty_usage_dict() -> None:
    """A convertible HTTP 200 with malformed usage: {} converts with usage=None."""
    response = _completion(
        content="partial",
        finish_reason="error",
        error={
            "code": 400,
            "message": "Gemini blocked the request: PROHIBITED_CONTENT",
        },
    )
    response["usage"] = {}

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=response)

    model = get_model(
        "openrouter/google/gemini-3.1-flash-lite",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
    )
    output = await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert output.stop_reason == "content_filter"
    assert output.usage is None
