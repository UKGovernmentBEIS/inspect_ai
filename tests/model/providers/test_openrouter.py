"""Tests for the OpenRouter provider's Anthropic prompt-caching support."""

import json
from typing import Any

import anyio
import httpx2
import pytest
from openai import APIError, BadRequestError, PermissionDeniedError
from openai.types.chat import ChatCompletion

from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelOutput, ModelUsage
from inspect_ai.model._openai import OpenAIResponseError
from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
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


# -- Context overflow errors ----------------------------------------------------

# Error bodies as OpenRouter returned them for a prompt that did not fit, by who
# rejected it. `message` and `metadata.raw` are verbatim, request ids removed.
OVERFLOW_BODIES: dict[str, tuple[dict[str, Any], str]] = {
    "openrouter-length-check": (
        {
            "message": "This endpoint's maximum context length is 128000 tokens. However, you requested about 329727 tokens (329727 of text input). Please reduce the length of the input, or use the context-compression plugin to compress your prompt automatically.",
            "code": 400,
            "metadata": {"provider_name": None},
        },
        "This endpoint's maximum context length is 128000 tokens. However, you requested about 329727 tokens (329727 of text input). Please reduce the length of the input, or use the context-compression plugin to compress your prompt automatically.",
    ),
    "deepinfra-output-reserved": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "raw": '{"error":{"message":"This model\'s maximum context length is 131072 tokens. However, you requested 65536 output tokens and your prompt contains at least 65537 input tokens, for a total of at least 131073 tokens. Please reduce the length of the input prompt or the number of requested output tokens. (parameter=input_tokens, value=65537)","type":"invalid_request_error","param":null,"code":null}}',
                "provider_name": "DeepInfra",
                "is_byok": False,
            },
        },
        "This model's maximum context length is 131072 tokens. However, you requested 65536 output tokens and your prompt contains at least 65537 input tokens, for a total of at least 131073 tokens. Please reduce the length of the input prompt or the number of requested output tokens. (parameter=input_tokens, value=65537)",
    ),
    "deepinfra-code-only": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "raw": '{"error":{"message":"Input too long: 144575 input tokens, limit is 131072 for this model","type":"invalid_request_error","param":null,"code":"context_length_exceeded"}}',
                "provider_name": "DeepInfra",
                "is_byok": False,
                "provider_error_code": "context_length_exceeded",
            },
        },
        "Input too long: 144575 input tokens, limit is 131072 for this model",
    ),
    "azure": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "raw": '{\n  "error": {\n    "message": "This model\'s maximum context length is 128000 tokens. However, your messages resulted in 140939 tokens. Please reduce the length of the messages.",\n    "type": "invalid_request_error",\n    "param": "messages",\n    "code": "context_length_exceeded"\n  }\n}',
                "provider_name": "Azure",
                "is_byok": False,
                "provider_error_code": "context_length_exceeded",
            },
        },
        "This model's maximum context length is 128000 tokens. However, your messages resulted in 140939 tokens. Please reduce the length of the messages.",
    ),
    "anthropic-on-vertex": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "raw": '{"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 301803 tokens > 200000 maximum"}}',
                "provider_name": "Google",
                "is_byok": False,
            },
        },
        "prompt is too long: 301803 tokens > 200000 maximum",
    ),
    "mistral": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "raw": '{"object":"error","message":"Prompt 575530 > 256000 maximum context length","type":"invalid_request_prompt_too_long","param":null,"code":"3059","raw_status_code":400}',
                "provider_name": "Mistral",
                "is_byok": False,
            },
        },
        "Prompt 575530 > 256000 maximum context length",
    ),
    "bedrock-nova": (
        {
            "message": "The model returned the following errors: Input Tokens Exceeded: Number of input tokens exceeds maximum length. Please update the input to try again.",
            "code": 400,
            "metadata": {"error_type": "invalid_request"},
        },
        "The model returned the following errors: Input Tokens Exceeded: Number of input tokens exceeds maximum length. Please update the input to try again.",
    ),
    "bedrock-quoted-upstream-message": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {
                "raw": '{"message":"The model returned the following errors: Mantle streaming error: ErrorEvent { error: APIError { type: \\"BadRequestError\\", code: Some(400), message: \\"This model\'s maximum context length is 262144 tokens. However, you requested 14383 output tokens and your prompt contains at least 247762 input tokens, for a total of at least 262145 tokens. Please reduce the length of the input prompt or the number of requested output tokens. (parameter=input_tokens, value=247762)\\", param: None } }"}',
                "provider_name": "Amazon Bedrock",
                "is_byok": False,
            },
        },
        'The model returned the following errors: Mantle streaming error: ErrorEvent { error: APIError { type: "BadRequestError", code: Some(400), message: "This model\'s maximum context length is 262144 tokens. However, you requested 14383 output tokens and your prompt contains at least 247762 input tokens, for a total of at least 262145 tokens. Please reduce the length of the input prompt or the number of requested output tokens. (parameter=input_tokens, value=247762)", param: None } }',
    ),
    "provider-message-in-error-string": (
        {
            "message": "Provider returned error",
            "code": 400,
            "metadata": {"raw": '{"error":"prompt is too long: 9 tokens > 8 maximum"}'},
        },
        "prompt is too long: 9 tokens > 8 maximum",
    ),
    "deepinfra-in-a-200-response": (
        {
            "code": 400,
            "message": "Input too long: 144575 input tokens, limit is 131072 for this model",
            "metadata": {
                "error_type": "invalid_request",
                "provider_code": "context_length_exceeded",
            },
        },
        "Input too long: 144575 input tokens, limit is 131072 for this model",
    ),
    "deepinfra-input-length-in-a-200-response": (
        {
            "code": 400,
            "message": "Upstream error from DeepInfra: Requested input length 56949 exceeds maximum input length 32767",
            "metadata": {"error_type": "invalid_request"},
        },
        "Upstream error from DeepInfra: Requested input length 56949 exceeds maximum input length 32767",
    ),
}

# errors that are not a context overflow
OTHER_BODIES: dict[str, Any] = {
    "provider-says-nothing": {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {
            "raw": '{"error":{"message":"Invalid request","type":"invalid_request_error","param":null,"code":null}}',
            "provider_name": "DeepInfra",
            "is_byok": False,
        },
    },
    "marker-outside-the-message": {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {
            "raw": '{"error":{"message":"Failed to call a function.","type":"invalid_request_error","code":"tool_use_failed","failed_generation":"The log says: maximum context length is 131072 tokens"}}',
            "provider_name": "Groq",
            "is_byok": False,
        },
    },
    "marker-in-a-body-with-no-message": {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {
            "raw": '{"error":{"code":"tool_use_failed","failed_generation":"The log says: maximum context length is 131072 tokens"}}',
            "provider_name": "Groq",
            "is_byok": False,
        },
    },
    "other-upstream-400": {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {"raw": '{"error":{"message":"Unsupported value"}}'},
    },
    "raw-not-a-string": {
        "message": "Provider returned error",
        "code": 400,
        "metadata": {"raw": {"error": {"message": "maximum context length"}}},
    },
    "no-metadata": {"message": "Provider returned error", "code": 400},
    "not-a-dict": "maximum context length",
}


def _bad_request(body: Any) -> BadRequestError:
    request = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return BadRequestError(
        "Error code: 400",
        response=httpx2.Response(400, request=request, json={"error": body}),
        body=body,
    )


@pytest.mark.parametrize("case", OVERFLOW_BODIES)
def test_context_overflow_400_is_model_length(case: str) -> None:
    body, message = OVERFLOW_BODIES[case]
    api = _make_api("meta-llama/llama-4-scout")

    output = api.handle_bad_request(_bad_request(body))

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == message


@pytest.mark.parametrize("case", OTHER_BODIES)
def test_other_400_is_still_an_error(case: str) -> None:
    api = _make_api("meta-llama/llama-4-scout")
    ex = _bad_request(OTHER_BODIES[case])

    assert api.handle_bad_request(ex) is ex


def _completion_error(monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
    """Make the chat completion request return a 200 response holding an error."""

    async def completion(*args: Any, **kwargs: Any) -> ChatCompletion:
        await anyio.sleep(0.01)
        return ChatCompletion.model_construct(error=body)

    monkeypatch.setattr(OpenAICompatibleAPI, "_generate_completion", completion)


@pytest.mark.anyio
@pytest.mark.parametrize("case", OVERFLOW_BODIES)
async def test_context_overflow_inside_a_200_response_is_model_length(
    case: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    body, message = OVERFLOW_BODIES[case]
    _completion_error(monkeypatch, body)
    api = _make_api("amazon/nova-micro-v1")

    result = await api.generate(
        [ChatMessageUser(content="hello")], [], "none", GenerateConfig()
    )

    assert isinstance(result, tuple)
    output, call = result
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == message
    assert call.error is True
    assert call.response == body
    assert call.time is not None and call.time > 0
    assert "request_id not registered" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("case", [c for c in OTHER_BODIES if c != "not-a-dict"])
async def test_other_error_inside_a_200_response_is_raised(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _completion_error(monkeypatch, OTHER_BODIES[case])
    api = _make_api("amazon/nova-micro-v1")

    with pytest.raises(OpenRouterError):
        await api.generate(
            [ChatMessageUser(content="hello")], [], "none", GenerateConfig()
        )


@pytest.mark.anyio
@pytest.mark.parametrize("code", [408, 429, 500, 502, 504])
async def test_retried_code_with_overflow_wording_is_still_retried(
    code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"code": code, "message": "maximum context length"}
    request = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    api = _make_api("amazon/nova-micro-v1")

    # streamed
    assert api.handle_stream_error(APIError("error", request, body=body)) is None

    # not streamed
    _completion_error(monkeypatch, body)
    with pytest.raises(OpenAIResponseError):
        await api.generate(
            [ChatMessageUser(content="hello")], [], "none", GenerateConfig()
        )


def test_403_with_overflow_wording_is_still_an_error() -> None:
    body = {"code": 403, "message": "maximum context length"}
    request = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    ex = PermissionDeniedError(
        "Error code: 403",
        response=httpx2.Response(403, request=request, json={"error": body}),
        body=body,
    )
    api = _make_api("amazon/nova-micro-v1")

    # chat completions, then the Responses API
    assert api.handle_bad_request(ex) is ex
    assert api.handle_stream_error(ex) is None


@pytest.mark.parametrize("case", OVERFLOW_BODIES)
def test_context_overflow_in_a_stream_is_model_length(case: str) -> None:
    body, message = OVERFLOW_BODIES[case]
    request = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    api = _make_api("amazon/nova-micro-v1")

    output = api.handle_stream_error(APIError(body["message"], request, body=body))

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output.completion == message


def test_other_error_in_a_stream_is_not_converted() -> None:
    body = OTHER_BODIES["other-upstream-400"]
    request = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    api = _make_api("amazon/nova-micro-v1")

    assert (
        api.handle_stream_error(APIError(body["message"], request, body=body)) is None
    )
