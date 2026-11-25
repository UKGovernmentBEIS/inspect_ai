"""Offline unit tests for Gemini Interactions API protocol conversion."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Any

import google.genai.interactions as inter
import pytest
from google.genai._gaos.types import (
    UNSET,
    UNSET_SENTINEL,
    UnrecognizedInt,
    UnrecognizedStr,
)
from google.genai.types import (
    HarmBlockMethod,
    HarmBlockThreshold,
    HarmCategory,
    SafetySetting,
    SafetySettingDict,
)

from inspect_ai._util.citation import (
    ContentCitation,
    DocumentCitation,
    DocumentRange,
    UrlCitation,
)
from inspect_ai._util.constants import BASE_64_DATA_REMOVED
from inspect_ai._util.content import (
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.logger import _warned
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._compaction.edit import TOOL_RESULT_REMOVED
from inspect_ai.model._generate_config import (
    GenerateConfig,
    ImageOutput,
    ResponseSchema,
)
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelUsage
from inspect_ai.model._providers._google_interactions import (
    INTERACTIONS_RESPONSE_ID_KEY,
    INTERACTIONS_STEPS_KEY,
    INTERACTIONS_THOUGHT_KEY,
    SKIP_THOUGHT_SIGNATURE_VALIDATOR,
    _acknowledge_safety_decisions_in_steps,
    find_previous_interaction_id,
    has_mixed_assistant_turn,
    interactions_chat_choices,
    interactions_citations_from_annotations,
    interactions_generation_config,
    interactions_input_steps,
    interactions_model_call_filter,
    interactions_model_output,
    interactions_safety_settings,
    interactions_status_to_stop_reason,
    interactions_stop_details,
    interactions_tool_choice,
    interactions_tools,
    interactions_usage_to_model_usage,
    is_interactions_native_tool_configured,
    redact_interactions_mcp_tools,
    resolve_stateful_chain,
    resolve_store_mode,
    sanitize_vertex_struct_value,
    serialize_interactions_obj,
    utf8_byte_offset_to_char_offset,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_COMPUTER_ARGS_KEY,
    GEMINI_FUNCTION_CALL_ID_KEY,
    GEMINI_FUNCTION_KEY,
    gemini_3_plus,
    gemini_has_thinking_config,
    gemini_is_latest,
    gemini_supports_minimal_thinking,
    gemini_supports_xhigh_thinking,
    gemini_thinking_only,
    is_gemini,
    is_gemini_1_5,
    is_gemini_2_0,
    is_gemini_2_5,
)
from inspect_ai.tool import Tool, ToolCall, ToolFunction, ToolInfo, ToolParams
from inspect_ai.tool._mcp._config import MCPServerConfigHTTP
from inspect_ai.tool._mcp._remote import mcp_server_tool
from inspect_ai.tool._tool_call import ToolCallError
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.tool._tool_info import REDACTED
from inspect_ai.tool._tools._code_execution import code_execution
from inspect_ai.tool._tools._computer._computer import computer
from inspect_ai.tool._tools._web_search._web_search import web_search
from inspect_ai.util._json import JSONSchema

# Minimal valid 1x1 transparent PNG bytes
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_TINY_PNG_URI = f"data:image/png;base64,{_TINY_PNG_B64}"
_TINY_WAV_B64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVEfmt ").decode("ascii")
_TINY_WAV_URI = f"data:audio/wav;base64,{_TINY_WAV_B64}"
_TINY_MP4_B64 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii")
_TINY_MP4_URI = f"data:video/mp4;base64,{_TINY_MP4_B64}"
_TINY_MOV_URI = f"data:video/quicktime;base64,{_TINY_MP4_B64}"
_TINY_PDF_B64 = base64.b64encode(b"%PDF-1.4\n%%EOF\n").decode("ascii")
_TINY_PDF_URI = f"data:application/pdf;base64,{_TINY_PDF_B64}"


@dataclass(frozen=True)
class _StubModelInfo:
    """Structural implementation of `InteractionsModelInfo` for offline tests."""

    model: str = "gemini-4-hydrogen"
    vertex: bool = False

    def service_model_name(self) -> str:
        return self.model

    def model_family(self) -> str:
        return self.model

    def is_vertex(self) -> bool:
        return self.vertex

    def is_latest(self) -> bool:
        return not self.vertex and gemini_is_latest(self.model)

    def is_gemini(self) -> bool:
        return is_gemini(self.model, self.is_latest())

    def is_gemini_1_5(self) -> bool:
        return is_gemini_1_5(self.model)

    def is_gemini_2_0(self) -> bool:
        return is_gemini_2_0(self.model)

    def is_gemini_2_5(self) -> bool:
        return is_gemini_2_5(self.model)

    def is_gemini_3_plus(self) -> bool:
        return gemini_3_plus(self.model, self.is_latest())

    def is_gemini_thinking(self) -> bool:
        return gemini_has_thinking_config(self.model, self.is_latest())

    def is_gemini_thinking_only(self) -> bool:
        return gemini_thinking_only(self.model, self.is_latest())

    def supports_minimal_thinking(self) -> bool:
        return gemini_supports_minimal_thinking(self.model)

    def supports_xhigh_thinking(self) -> bool:
        return gemini_supports_xhigh_thinking(self.model)


@pytest.fixture(autouse=True)
def _clear_warn_once_cache() -> None:
    """Ensure warn_once emits deterministically in every test."""
    _warned.clear()


# ===========================================================================
# Group 1: Serialization, Sentinel Stripping & Redaction
# ===========================================================================


def test_serialize_text_response_format_emits_schema_alias() -> None:
    fmt = inter.TextResponseFormat(
        mime_type="application/json",
        schema_={"type": "object", "properties": {"answer": {"type": "integer"}}},
    )
    serialized = serialize_interactions_obj(fmt)
    assert serialized == {
        "type": "text",
        "mime_type": "application/json",
        "schema": {"type": "object", "properties": {"answer": {"type": "integer"}}},
    }
    assert "schema_" not in serialized
    assert UNSET_SENTINEL not in json.dumps(serialized)


def test_serialize_strips_unset_and_sentinel_recursively() -> None:
    assert serialize_interactions_obj(UNSET) is None
    assert serialize_interactions_obj(UNSET_SENTINEL) is None

    nested = {
        "a": UNSET,
        "b": UNSET_SENTINEL,
        "c": None,
        "d": 1,
        "e": [UNSET, "ok", UNSET_SENTINEL, {"nested_unset": UNSET, "keep": True}],
        "f": (UNSET, 42, UNSET_SENTINEL),
    }
    cleaned = serialize_interactions_obj(nested)
    assert cleaned == {
        "c": None,
        "d": 1,
        "e": ["ok", {"keep": True}],
        "f": [42],
    }
    assert UNSET_SENTINEL not in json.dumps(cleaned)


def test_serialize_preserves_usage_model_extra_and_unrecognized_types() -> None:
    usage = inter.Usage.model_validate(
        {
            "total_input_tokens": 69,
            "total_output_tokens": 8,
            "model_invocation_token_counts": [
                {"prompt_tokens_details": [{"modality": "text", "tokens": 69}]}
            ],
            "non_grounding_model_invocation_token_counts": [
                {"candidates_tokens_details": [{"modality": "text", "tokens": 8}]}
            ],
        }
    )
    serialized = serialize_interactions_obj(usage)
    assert serialized["total_input_tokens"] == 69
    assert serialized["model_invocation_token_counts"] == [
        {"prompt_tokens_details": [{"modality": "text", "tokens": 69}]}
    ]
    assert serialized["non_grounding_model_invocation_token_counts"] == [
        {"candidates_tokens_details": [{"modality": "text", "tokens": 8}]}
    ]

    unrec_str = serialize_interactions_obj(UnrecognizedStr("future_status"))
    assert type(unrec_str) is str
    assert unrec_str == "future_status"

    unrec_int = serialize_interactions_obj(UnrecognizedInt(999))
    assert type(unrec_int) is int
    assert unrec_int == 999

    unknown = inter.UnknownStep(raw={"type": "future_step", "x": 1})
    assert serialize_interactions_obj(unknown) == {"type": "future_step", "x": 1}

    for prim in (None, True, False, 0, 7, 3.14, "hello"):
        assert serialize_interactions_obj(prim) == prim


def test_model_call_filter_and_mcp_redaction() -> None:
    request: dict[str, Any] = {
        "input": [
            {
                "type": "user_input",
                "content": [
                    {"type": "text", "text": "describe this"},
                    {
                        "type": "image",
                        "data": _TINY_PNG_B64,
                        "mime_type": "image/png",
                    },
                ],
            }
        ],
        "tools": [
            {
                "type": "mcp_server",
                "name": "docs",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer secret-token", "X-Key": "abc"},
            },
            {"type": "function", "name": "ping", "description": "ping"},
        ],
    }

    redacted = redact_interactions_mcp_tools(request)
    assert redacted is not request
    assert redacted["tools"][0]["headers"] == {
        "Authorization": REDACTED,
        "X-Key": REDACTED,
    }
    # Original wire request is never mutated
    assert request["tools"][0]["headers"]["Authorization"] == "Bearer secret-token"

    # Unchanged when no mcp_server headers exist
    plain_req: dict[str, Any] = {"tools": [{"type": "google_search"}]}
    assert redact_interactions_mcp_tools(plain_req) is plain_req

    # ModelCall filter strips base64 media payloads cleanly
    call = ModelCall.create(
        request=redacted,
        response={"status": "completed"},
        filter=interactions_model_call_filter,
    )
    input_steps = call.request["input"]
    assert isinstance(input_steps, list)
    first_step = input_steps[0]
    assert isinstance(first_step, dict)
    content_list = first_step["content"]
    assert isinstance(content_list, list)
    img_item = content_list[1]
    assert isinstance(img_item, dict)
    assert img_item["data"] == BASE_64_DATA_REMOVED


# ===========================================================================
# Group 2: Input Step Conversion, Stateful Chaining & Store Mode
# ===========================================================================


def test_input_steps_system_extraction_and_empty_text_omission(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="You are helpful."),
        ChatMessageSystem(
            content=[
                ContentText(text="Be concise."),
                ContentImage(image=_TINY_PNG_URI),
            ]
        ),
        ChatMessageUser(content=""),
        ChatMessageUser(
            content=[
                ContentText(text=""),
                ContentImage(image=_TINY_PNG_URI),
            ]
        ),
        ChatMessageUser(content="What is 2+2?"),
    ]
    with caplog.at_level(logging.WARNING):
        result = interactions_input_steps(messages, model_info)

    # NamedTuple supports both tuple unpacking and attribute access
    steps, system_instruction = result
    assert result.steps == steps
    assert result.system_instruction == system_instruction

    assert system_instruction == "You are helpful.\n\nBe concise."
    assert any(
        "system_instruction only supports text" in r.message for r in caplog.records
    )

    # Empty user message dropped; sibling image preserved without empty text item
    assert len(steps) == 2
    assert steps[0] == {
        "type": "user_input",
        "content": [{"type": "image", "data": _TINY_PNG_B64, "mime_type": "image/png"}],
    }
    assert steps[1] == {
        "type": "user_input",
        "content": [{"type": "text", "text": "What is 2+2?"}],
    }
    # Validate against real SDK Step models
    for step in steps:
        validated = inter.UserInputStep.model_validate(step)
        assert validated.type == "user_input"


def test_input_steps_multi_turn_stateless_replay() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="Use tools."),
        ChatMessageUser(content="Weather in Tokyo?"),
        ChatMessageAssistant(
            content=[
                ContentReasoning(
                    reasoning="sig_turn1",
                    signature="sig_turn1",
                    summary="Need weather tool.",
                    redacted=True,
                    internal={INTERACTIONS_THOUGHT_KEY: True},
                ),
                ContentReasoning(
                    reasoning="",
                    redacted=True,
                    internal={
                        GEMINI_FUNCTION_CALL_ID_KEY: "call_1",
                        GEMINI_FUNCTION_KEY: "get_weather",
                    },
                ),
            ],
            tool_calls=[
                ToolCall(
                    id="call_1",
                    function="get_weather",
                    arguments={"city": "Tokyo"},
                )
            ],
        ),
        ChatMessageTool(
            tool_call_id="call_1",
            function="get_weather",
            content='{"temp_c": 22}',
        ),
        ChatMessageAssistant(content="It is 22C in Tokyo."),
        ChatMessageUser(content="Thanks!"),
    ]
    steps, sys_instr = interactions_input_steps(messages, model_info)
    assert sys_instr == "Use tools."
    assert [s["type"] for s in steps] == [
        "user_input",
        "thought",
        "function_call",
        "function_result",
        "model_output",
        "user_input",
    ]
    assert steps[1]["signature"] == "sig_turn1"
    assert steps[2] == {
        "type": "function_call",
        "id": "call_1",
        "name": "get_weather",
        "arguments": {"city": "Tokyo"},
    }
    assert steps[3] == {
        "type": "function_result",
        "call_id": "call_1",
        "name": "get_weather",
        "result": '{"temp_c": 22}',
        "is_error": False,
    }


def test_stateful_chaining_scan_slice_and_fallback() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="System prompt"),
        ChatMessageUser(content="Turn 1"),
        ChatMessageAssistant(
            content="Reply 1",
            metadata={INTERACTIONS_RESPONSE_ID_KEY: "v1_int_1"},
        ),
        ChatMessageUser(content="Turn 2"),
        ChatMessageAssistant(
            content="Reply 2",
            metadata={INTERACTIONS_RESPONSE_ID_KEY: "v1_int_2"},
        ),
        ChatMessageUser(content="Turn 3"),
    ]

    prev_id, idx = find_previous_interaction_id(messages)
    assert prev_id == "v1_int_2"
    assert idx == 4

    chain = resolve_stateful_chain(messages)
    assert chain.previous_interaction_id == "v1_int_2"
    assert chain.resumed_from_index == 4
    assert len(chain.messages) == 1
    assert chain.messages[0].text == "Turn 3"

    # Explicit previous_interaction_id matching earlier turn
    earlier = resolve_stateful_chain(
        messages, explicit_previous_interaction_id="v1_int_1"
    )
    assert earlier.previous_interaction_id == "v1_int_1"
    assert earlier.resumed_from_index == 2
    assert len(earlier.messages) == 3

    # Missing ID falls back safely to full replay
    missing = resolve_stateful_chain(
        messages, explicit_previous_interaction_id="v1_unknown"
    )
    assert missing.previous_interaction_id is None
    assert missing.resumed_from_index is None
    assert len(missing.messages) == len(messages)

    # interactions_input_steps slices after matching ID while preserving system_instruction
    sliced_steps, sys_instr = interactions_input_steps(
        messages, model_info, previous_interaction_id="v1_int_2"
    )
    assert sys_instr == "System prompt"
    assert sliced_steps == [
        {"type": "user_input", "content": [{"type": "text", "text": "Turn 3"}]}
    ]

    # Unmatched previous_interaction_id replays all non-system messages
    full_steps, _ = interactions_input_steps(
        messages, model_info, previous_interaction_id="v1_not_in_history"
    )
    assert len(full_steps) == 5


def test_has_mixed_assistant_turn_and_resolve_store_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pure_text_steps: list[dict[str, Any]] = [
        {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
        {"type": "model_output", "content": [{"type": "text", "text": "hello"}]},
    ]
    pure_call_steps: list[dict[str, Any]] = [
        {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
        {"type": "thought", "signature": "sig"},
        {"type": "function_call", "id": "c1", "name": "f", "arguments": {}},
    ]
    mixed_steps: list[dict[str, Any]] = [
        {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
        {"type": "model_output", "content": [{"type": "text", "text": "Calling tool"}]},
        {"type": "function_call", "id": "c1", "name": "f", "arguments": {}},
    ]

    assert not has_mixed_assistant_turn(pure_text_steps)
    assert not has_mixed_assistant_turn(pure_call_steps)
    assert has_mixed_assistant_turn(mixed_steps)

    # Default stateless mode
    default_mode = resolve_store_mode(
        interactions_store=None,
        background=None,
        previous_interaction_id=None,
        steps=pure_text_steps,
        is_vertex=False,
    )
    assert default_mode.store is False
    assert default_mode.background is False
    assert default_mode.fallback_reason is None

    # background=True enables store
    bg_mode = resolve_store_mode(
        interactions_store=None,
        background=True,
        previous_interaction_id=None,
        steps=pure_text_steps,
        is_vertex=True,
    )
    assert bg_mode.store is True
    assert bg_mode.background is True

    # Gemini API permits store=True on mixed assistant turns
    gemini_mixed = resolve_store_mode(
        interactions_store=True,
        background=None,
        previous_interaction_id=None,
        steps=mixed_steps,
        is_vertex=False,
    )
    assert gemini_mixed.store is True
    assert gemini_mixed.background is False
    assert gemini_mixed.fallback_reason is None

    # Vertex AI falls back to store=False on mixed assistant turn without previous_interaction_id
    with caplog.at_level(logging.WARNING):
        vertex_mixed = resolve_store_mode(
            interactions_store=True,
            background=None,
            previous_interaction_id=None,
            steps=mixed_steps,
            is_vertex=True,
        )
    assert vertex_mixed.store is False
    assert vertex_mixed.background is False
    assert vertex_mixed.fallback_reason == "vertex_mixed_assistant_turn"
    assert any("falling back to store=False" in r.message for r in caplog.records)

    # Vertex AI with previous_interaction_id keeps store=True
    vertex_chained = resolve_store_mode(
        interactions_store=True,
        background=None,
        previous_interaction_id="v1_prev",
        steps=mixed_steps,
        is_vertex=True,
    )
    assert vertex_chained.store is True
    assert vertex_chained.background is False
    assert vertex_chained.previous_interaction_id == "v1_prev"


# ===========================================================================
# Group 3: Reasoning, Thought Signatures & Gemini 4 Guardrails
# ===========================================================================


def test_thought_signature_interleaved_and_parallel_no_duplication() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")

    # Parallel function calls after ONE ThoughtStep -> never duplicate signature
    interaction = inter.Interaction.model_validate(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "thought",
                    "signature": "sig1",
                    "summary": [{"type": "text", "text": "Check two cities"}],
                },
                {
                    "type": "function_call",
                    "id": "fc1",
                    "name": "get_weather",
                    "arguments": {"city": "Tokyo"},
                },
                {
                    "type": "function_call",
                    "id": "fc2",
                    "name": "get_weather",
                    "arguments": {"city": "Paris"},
                },
            ],
        }
    )
    output = interactions_model_output(interaction, "gemini-4-hydrogen")
    replayed_steps, _ = interactions_input_steps(
        [ChatMessageUser(content="Weather?"), output.message],
        model_info,
    )
    assert [s["type"] for s in replayed_steps] == [
        "user_input",
        "thought",
        "function_call",
        "function_call",
    ]
    thought_steps = [s for s in replayed_steps if s["type"] == "thought"]
    assert len(thought_steps) == 1
    assert thought_steps[0]["signature"] == "sig1"
    assert thought_steps[0]["summary"] == [{"type": "text", "text": "Check two cities"}]

    # Interleaved ordering: thought_1 -> server_tool -> thought_2 -> model_output -> function_call
    interleaved = inter.Interaction.model_validate(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {"type": "thought", "signature": "sig_a"},
                {
                    "type": "google_search_call",
                    "id": "gs_1",
                    "arguments": {"queries": ["tokyo population"]},
                    "signature": "sig_gs",
                },
                {
                    "type": "google_search_result",
                    "call_id": "gs_1",
                    "result": [{"search_suggestions": "Tokyo"}],
                },
                {"type": "thought", "signature": "sig_b"},
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Checking weather too."}],
                },
                {
                    "type": "function_call",
                    "id": "fc_3",
                    "name": "get_weather",
                    "arguments": {"city": "Tokyo"},
                },
            ],
        }
    )
    interleaved_out = interactions_model_output(interleaved, "gemini-4-hydrogen")
    replayed_interleaved, _ = interactions_input_steps(
        [ChatMessageUser(content="Info?"), interleaved_out.message],
        model_info,
    )
    assert [s["type"] for s in replayed_interleaved] == [
        "user_input",
        "thought",
        "google_search_call",
        "google_search_result",
        "thought",
        "model_output",
        "function_call",
    ]
    assert replayed_interleaved[1]["signature"] == "sig_a"
    assert replayed_interleaved[2]["signature"] == "sig_gs"
    assert replayed_interleaved[4]["signature"] == "sig_b"


def test_unsigned_function_call_skip_validator_and_foreign_reasoning_stripping() -> (
    None
):
    gemini4 = _StubModelInfo("gemini-4-hydrogen")
    gemini25 = _StubModelInfo("gemini-2.5-pro")

    # Unsigned client function call on Gemini 4 -> selective skip_thought_signature_validator
    unsigned_msg = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(id="c1", function="f1", arguments={"x": 1}),
            ToolCall(id="c2", function="f2", arguments={"x": 2}),
        ],
    )
    steps_g4, _ = interactions_input_steps([unsigned_msg], gemini4)
    assert [s["type"] for s in steps_g4] == [
        "thought",
        "function_call",
        "function_call",
    ]
    assert steps_g4[0] == {
        "type": "thought",
        "signature": SKIP_THOUGHT_SIGNATURE_VALIDATOR,
    }

    # Gemini 2.5 does NOT inject skip_thought_signature_validator
    steps_g25, _ = interactions_input_steps([unsigned_msg], gemini25)
    assert [s["type"] for s in steps_g25] == ["function_call", "function_call"]

    # Foreign-provider reasoning stripped (Anthropic & OpenAI rs_*)
    foreign_anthro = ChatMessageAssistant(
        model="anthropic/claude-sonnet-4-5",
        content=[
            ContentReasoning(
                reasoning="Claude thinking",
                signature="anthro_opaque_sig",
                redacted=False,
                internal={"provider": "anthropic"},
            ),
            ContentText(text="Final answer"),
        ],
    )
    steps_anthro, _ = interactions_input_steps([foreign_anthro], gemini4)
    assert [s["type"] for s in steps_anthro] == ["model_output"]
    assert "anthro_opaque_sig" not in json.dumps(steps_anthro)

    foreign_openai_with_tool = ChatMessageAssistant(
        model="openai/gpt-5",
        content=[
            ContentReasoning(
                reasoning="rs_encrypted_123",
                signature="rs_encrypted_123",
                redacted=True,
            ),
        ],
        tool_calls=[ToolCall(id="tc1", function="lookup", arguments={})],
    )
    steps_oai, _ = interactions_input_steps([foreign_openai_with_tool], gemini4)
    assert [s["type"] for s in steps_oai] == ["thought", "function_call"]
    assert steps_oai[0]["signature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert "rs_encrypted_123" not in json.dumps(steps_oai)


@pytest.mark.parametrize(
    ("model_name", "effort", "expected_level", "expect_warning"),
    [
        ("gemini-4-hydrogen", "low", "low", False),
        ("gemini-4-hydrogen", "medium", "medium", False),
        ("gemini-4-hydrogen", "high", "high", False),
        ("gemini-4-hydrogen", "xhigh", "xhigh", False),
        ("gemini-4-hydrogen", "max", "xhigh", False),
        ("gemini-4-hydrogen", "minimal", "low", True),
        ("gemini-4-neon", "xhigh", "xhigh", False),
        ("gemini-4-neon", "minimal", "low", True),
        ("gemini-3-flash-preview", "minimal", "minimal", False),
        ("gemini-3-flash-preview", "xhigh", "high", False),
    ],
)
def test_thinking_level_mapping_and_minimal_clamping(
    model_name: str,
    effort: Any,
    expected_level: str,
    expect_warning: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    model_info = _StubModelInfo(model_name)
    with caplog.at_level(logging.WARNING):
        gen_cfg, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort=effort),
            tools=[],
            tool_choice="auto",
            model_info=model_info,
        )
    assert gen_cfg["thinking_level"] == expected_level
    has_warn = any("minimal" in r.message.lower() for r in caplog.records)
    assert has_warn is expect_warning
    # Validate with SDK GenerationConfig
    validated = inter.GenerationConfig.model_validate(gen_cfg)
    assert validated.thinking_level == expected_level


def test_reasoning_tokens_omitted_and_reasoning_summary_mapped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    with caplog.at_level(logging.WARNING):
        gen_cfg, _ = interactions_generation_config(
            GenerateConfig(reasoning_tokens=4096, reasoning_summary="detailed"),
            tools=[],
            tool_choice="auto",
            model_info=model_info,
        )
    assert "thinking_budget" not in gen_cfg
    assert gen_cfg["thinking_summaries"] == "auto"
    assert any("thinking_budget" in r.message for r in caplog.records)

    gen_cfg_none, _ = interactions_generation_config(
        GenerateConfig(reasoning_summary="none"),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert gen_cfg_none["thinking_summaries"] == "none"


# ===========================================================================
# Group 4: Multimodal Inputs, Tool Results & Vertex Struct Sanitization
# ===========================================================================


def test_multimodal_all_five_types_and_video_normalizations() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    msg = ChatMessageUser(
        content=[
            ContentText(text="Analyze all media"),
            ContentImage(image=_TINY_PNG_URI, detail="original"),
            ContentImage(image="gs://bucket/img.jpg", detail="low"),
            ContentAudio(audio=_TINY_WAV_URI, format="wav"),
            ContentAudio(audio="gs://bucket/clip.mp3", format="mp3"),
            ContentVideo(
                video=_TINY_MOV_URI,
                format="mov",
                internal={"processing": "AGENTIC", "resolution": "HIGH"},
            ),
            ContentVideo(
                video="https://youtu.be/dQw4w9WgXcQ",
                format="mp4",
                internal={"processing": {"type": "STATIC", "fps": 1.5}},
            ),
            ContentDocument(document=_TINY_PDF_URI, mime_type="application/pdf"),
            ContentDocument(
                document="gs://bucket/sheet.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        ]
    )
    steps, _ = interactions_input_steps([msg], model_info)
    assert len(steps) == 1
    content = steps[0]["content"]
    assert len(content) == 9

    assert content[0] == {"type": "text", "text": "Analyze all media"}
    assert content[1] == {
        "type": "image",
        "data": _TINY_PNG_B64,
        "mime_type": "image/png",
        "resolution": "ultra_high",
    }
    assert content[2] == {
        "type": "image",
        "uri": "gs://bucket/img.jpg",
        "mime_type": "image/jpeg",
        "resolution": "low",
    }
    assert content[3] == {
        "type": "audio",
        "data": _TINY_WAV_B64,
        "mime_type": "audio/wav",
    }
    assert content[4] == {
        "type": "audio",
        "uri": "gs://bucket/clip.mp3",
        "mime_type": "audio/mpeg",
    }
    # video/quicktime -> video/mov, AGENTIC -> agentic, HIGH -> high
    assert content[5] == {
        "type": "video",
        "data": _TINY_MP4_B64,
        "mime_type": "video/mov",
        "resolution": "high",
        "processing": "agentic",
    }
    assert content[6] == {
        "type": "video",
        "uri": "https://youtu.be/dQw4w9WgXcQ",
        "processing": {"type": "static", "fps": 1.5},
    }
    assert content[7] == {
        "type": "document",
        "data": _TINY_PDF_B64,
        "mime_type": "application/pdf",
    }
    assert content[8] == {
        "type": "document",
        "uri": "gs://bucket/sheet.xlsx",
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }

    # Validate entire UserInputStep against real SDK schema
    validated = inter.UserInputStep.model_validate(steps[0])
    assert validated.content is not None
    assert len(validated.content) == 9
    vid5 = validated.content[5]
    assert isinstance(vid5, inter.VideoContent)
    assert vid5.mime_type == "video/mov"
    assert vid5.processing == "agentic"
    assert type(vid5.processing) is str


def test_tool_results_errors_images_and_contiguous_non_image_batching() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    messages: list[ChatMessage] = [
        ChatMessageTool(
            tool_call_id="c1",
            function="render_chart",
            content=[
                ContentText(text="Rendered successfully."),
                ContentImage(image=_TINY_PNG_URI),
            ],
        ),
        ChatMessageTool(
            tool_call_id="c2",
            function="fetch_report",
            content=[
                ContentText(text="Attached PDF."),
                ContentDocument(document=_TINY_PDF_URI, mime_type="application/pdf"),
            ],
        ),
        ChatMessageTool(
            tool_call_id="c3",
            function="transcribe_audio",
            content=[
                ContentText(text="Audio clip attached."),
                ContentAudio(audio=_TINY_WAV_URI, format="wav"),
            ],
        ),
        ChatMessageTool(
            tool_call_id="c4",
            function="failing_tool",
            content="",
            error=ToolCallError("unknown", "Permission denied"),
        ),
    ]

    steps, _ = interactions_input_steps(messages, model_info)

    # All 4 function_result steps stay contiguous; non-image attachments batched into ONE trailing user_input
    assert [s["type"] for s in steps] == [
        "function_result",
        "function_result",
        "function_result",
        "function_result",
        "user_input",
    ]
    assert steps[0]["result"] == [
        {"type": "text", "text": "Rendered successfully."},
        {"type": "image", "data": _TINY_PNG_B64, "mime_type": "image/png"},
    ]
    assert steps[0]["is_error"] is False
    assert steps[1]["result"] == "Attached PDF."
    assert steps[2]["result"] == "Audio clip attached."
    assert steps[3]["is_error"] is True
    assert steps[3]["result"] == "Permission denied"

    # Single trailing user_input step contains PDF + audio in order
    assert [item["type"] for item in steps[4]["content"]] == ["document", "audio"]

    # Every emitted step validates cleanly with SDK models
    for step in steps[:4]:
        inter.FunctionResultStep.model_validate(step)
    inter.UserInputStep.model_validate(steps[4])


def test_vertex_struct_empty_list_sanitizer() -> None:
    payload_with_empty = {"items": [], "nested": {"tags": []}}
    payload_non_empty = {"items": [1, 2], "nested": {"tags": ["a"]}}

    # On Vertex, dict containing nested [] is serialized to compact JSON string
    sanitized_vertex = sanitize_vertex_struct_value(payload_with_empty, is_vertex=True)
    assert isinstance(sanitized_vertex, str)
    assert json.loads(sanitized_vertex) == payload_with_empty

    # Validated against SDK FunctionResultStep
    step = inter.FunctionResultStep.model_validate(
        {
            "type": "function_result",
            "call_id": "c1",
            "name": "search",
            "result": sanitized_vertex,
        }
    )
    assert step.result == sanitized_vertex

    # Non-empty dict stays dict on Vertex; empty-list dict stays dict on Gemini API
    assert (
        sanitize_vertex_struct_value(payload_non_empty, is_vertex=True)
        == payload_non_empty
    )
    assert (
        sanitize_vertex_struct_value(payload_with_empty, is_vertex=False)
        == payload_with_empty
    )
    assert sanitize_vertex_struct_value("plain text", is_vertex=True) == "plain text"


def test_computer_use_roundtrip_and_safety_acknowledgement() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    interaction = inter.Interaction.model_validate(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {"type": "thought", "signature": "sig_cu"},
                {
                    "type": "function_call",
                    "id": "cu_1",
                    "name": "click_at",
                    "arguments": {"x": 500, "y": 500},
                },
            ],
        }
    )
    out = interactions_model_output(interaction, "gemini-4-hydrogen", computer_use=True)
    assert out.message.tool_calls is not None
    assert out.message.tool_calls[0].function == "computer"
    assert out.message.tool_calls[0].arguments["action"] == "left_click"

    # Replay assistant call + computer tool screenshot result
    tool_msg = ChatMessageTool(
        tool_call_id="cu_1",
        function="computer",
        content=[ContentText(text="clicked"), ContentImage(image=_TINY_PNG_URI)],
    )
    steps, _ = interactions_input_steps(
        [ChatMessageUser(content="Click center"), out.message, tool_msg],
        model_info,
    )
    assert [s["type"] for s in steps] == [
        "user_input",
        "thought",
        "function_call",
        "function_result",
    ]
    assert steps[2]["name"] == "click_at"
    assert steps[2]["arguments"] == {"x": 500, "y": 500}
    assert steps[3]["name"] == "click_at"
    assert isinstance(steps[3]["result"], list)
    assert steps[3]["result"][1]["type"] == "image"
    assert "safety_acknowledgement" in steps[3]["result"][0]["text"]


# ===========================================================================
# Group 5: Tools & tool_choice Conversion
# ===========================================================================


def test_client_function_preserves_full_json_schema_without_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    complex_params = ToolParams(
        properties={
            "filter": JSONSchema(
                anyOf=[
                    JSONSchema(
                        type="string", pattern="^[a-z]+$", minLength=1, maxLength=32
                    ),
                    JSONSchema(
                        type="object",
                        properties={
                            "field": JSONSchema(type="string", enum=["name", "age"]),
                            "limit": JSONSchema(type="integer", minimum=1, maximum=100),
                        },
                        required=["field"],
                        additionalProperties=False,
                    ),
                ],
                examples=["active"],
            )
        },
        required=["filter"],
        additionalProperties=False,
    )
    fn_tool = ToolInfo(
        name="query_db",
        description="Run structured query",
        parameters=complex_params,
    )
    with caplog.at_level(logging.WARNING):
        wire_tools = interactions_tools([fn_tool], model_info)

    assert len(caplog.records) == 0
    assert len(wire_tools) == 1
    wire = wire_tools[0]
    assert wire["type"] == "function"
    assert wire["name"] == "query_db"
    assert wire["parameters"]["additionalProperties"] is False
    filter_schema = wire["parameters"]["properties"]["filter"]
    assert filter_schema["examples"] == ["active"]
    assert len(filter_schema["anyOf"]) == 2
    assert filter_schema["anyOf"][0]["pattern"] == "^[a-z]+$"
    assert filter_schema["anyOf"][1]["properties"]["limit"]["minimum"] == 1
    assert filter_schema["anyOf"][1]["additionalProperties"] is False
    # Validate with SDK Function model
    validated = inter.Function.model_validate(wire)
    assert validated.name == "query_db"


def _tool_to_info(tool_obj: Tool) -> ToolInfo:
    td = ToolDef(tool_obj)
    return ToolInfo(
        name=td.name,
        description=td.description,
        parameters=td.parameters,
        options=td.options,
    )


def test_all_builtin_and_server_tools_conversion() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")

    ws_tool = _tool_to_info(web_search({"gemini": {"search_types": ["web_search"]}}))
    ce_tool = _tool_to_info(code_execution(providers={"google": True}))
    cu_tool = _tool_to_info(computer())
    mcp_tool = _tool_to_info(
        mcp_server_tool(
            MCPServerConfigHTTP(
                type="http",
                name="github",
                url="https://mcp.example.com",
                headers={"Authorization": "Bearer secret"},
                tools=["list_issues", "get_pr"],
            )
        )
    )
    url_ctx_tool = ToolInfo(
        name="url_context",
        description="Fetch URL context",
        options={"type": "url_context"},
    )
    fs_tool = ToolInfo(
        name="file_search",
        description="Search file stores",
        options={
            "type": "file_search",
            "file_search_store_names": ["stores/docs"],
            "top_k": 5,
            "metadata_filter": "lang='en'",
        },
    )
    maps_tool = ToolInfo(
        name="google_maps",
        description="Maps grounding",
        options={
            "type": "google_maps",
            "enable_widget": True,
            "latitude": 37.7749,
            "longitude": -122.4194,
        },
    )

    all_tools = [
        ws_tool,
        ce_tool,
        cu_tool,
        mcp_tool,
        url_ctx_tool,
        fs_tool,
        maps_tool,
    ]
    assert is_interactions_native_tool_configured(all_tools, model_info)

    wire = interactions_tools(all_tools, model_info)
    assert [t["type"] for t in wire] == [
        "google_search",
        "code_execution",
        "computer_use",
        "mcp_server",
        "url_context",
        "file_search",
        "google_maps",
    ]

    # Validate every single tool dict against its exact SDK Pydantic model
    assert inter.GoogleSearch.model_validate(wire[0]).search_types == ["web_search"]
    assert inter.CodeExecution.model_validate(wire[1]).type == "code_execution"
    assert inter.ComputerUse.model_validate(wire[2]).environment == "browser"
    mcp_model = inter.MCPServer.model_validate(wire[3])
    assert mcp_model.name == "github"
    assert mcp_model.url == "https://mcp.example.com"
    assert mcp_model.headers == {"Authorization": "Bearer secret"}
    assert mcp_model.allowed_tools is not None
    assert mcp_model.allowed_tools[0].tools == ["list_issues", "get_pr"]
    assert inter.URLContext.model_validate(wire[4]).type == "url_context"
    fs_model = inter.FileSearch.model_validate(wire[5])
    assert fs_model.file_search_store_names == ["stores/docs"]
    assert fs_model.top_k == 5
    maps_model = inter.GoogleMaps.model_validate(wire[6])
    assert maps_model.enable_widget is True
    assert maps_model.latitude == pytest.approx(37.7749)

    # Disabling internal_tools converts everything to client functions
    disabled_wire = interactions_tools(
        [ws_tool, ce_tool], model_info, GenerateConfig(internal_tools=False)
    )
    assert all(t["type"] == "function" for t in disabled_wire)
    assert not is_interactions_native_tool_configured(
        [ws_tool, ce_tool], model_info, GenerateConfig(internal_tools=False)
    )


def test_tool_choice_mapping_and_mixed_tools_validated() -> None:
    fn_only = [{"type": "function", "name": "foo"}]
    native_only = [{"type": "google_search"}]
    mixed = [{"type": "function", "name": "foo"}, {"type": "google_search"}]

    assert interactions_tool_choice("auto", []) is None
    assert interactions_tool_choice("auto", fn_only) == "auto"
    assert interactions_tool_choice("auto", native_only) == "auto"
    assert interactions_tool_choice("auto", mixed) == "validated"
    assert interactions_tool_choice("any", fn_only) == "any"
    assert interactions_tool_choice("none", fn_only) == "none"

    forced = interactions_tool_choice(ToolFunction(name="foo"), fn_only)
    assert forced == {"allowed_tools": {"mode": "any", "tools": ["foo"]}}
    validated_tc = inter.ToolChoiceConfig.model_validate(forced)
    assert validated_tc.allowed_tools is not None
    assert validated_tc.allowed_tools.mode == "any"
    assert validated_tc.allowed_tools.tools == ["foo"]


def test_mcp_tool_redacted_credentials_raises() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    live_mcp_tool = _tool_to_info(
        mcp_server_tool(
            MCPServerConfigHTTP(
                type="http",
                name="docs",
                url="https://example.com/mcp",
                tools="all",
                headers={"Authorization": "Bearer real-secret"},
            )
        )
    )
    # Round-trip through model_dump() as Inspect eval logs do (redacts headers)
    redacted_tool = ToolInfo.model_validate(live_mcp_tool.model_dump())
    with pytest.raises(ValueError, match="redacted credentials"):
        interactions_tools([redacted_tool], model_info)


# ===========================================================================
# Group 6: GenerationConfig, ResponseFormat, SafetySetting & Guardrails
# ===========================================================================


def test_generation_config_response_format_and_guardrails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    schema = ResponseSchema(
        name="answer_schema",
        json_schema=JSONSchema(
            type="object",
            properties={"answer": JSONSchema(type="string")},
            required=["answer"],
        ),
    )

    # Canonical TextResponseFormat + valid sampling params
    gen_cfg, resp_fmt = interactions_generation_config(
        GenerateConfig(
            max_tokens=1024,
            stop_seqs=["END"],
            seed=42,
            temperature=0.7,
            top_p=0.95,
            response_schema=schema,
        ),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert gen_cfg == {
        "max_output_tokens": 1024,
        "stop_sequences": ["END"],
        "seed": 42,
        "temperature": 0.7,
        "top_p": 0.95,
    }
    assert isinstance(resp_fmt, dict)
    assert resp_fmt["type"] == "text"
    assert resp_fmt["mime_type"] == "application/json"
    assert resp_fmt["schema"]["required"] == ["answer"]
    validated_fmt = inter.TextResponseFormat.model_validate(resp_fmt)
    assert validated_fmt.mime_type == "application/json"

    # Combined text JSON schema + image output modality -> list[ResponseFormat]
    _, combined_fmt = interactions_generation_config(
        GenerateConfig(
            response_schema=schema,
            modalities=[ImageOutput()],
        ),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert isinstance(combined_fmt, list)
    assert [f["type"] for f in combined_fmt] == ["text", "image"]
    inter.ImageResponseFormat.model_validate(combined_fmt[1])

    # Out-of-range sampling + unsupported params -> warned & omitted
    with caplog.at_level(logging.WARNING):
        guarded_cfg, _ = interactions_generation_config(
            GenerateConfig(
                temperature=2.5,
                top_p=1.5,
                top_k=40,
                frequency_penalty=0.5,
                presence_penalty=0.5,
                logprobs=True,
                top_logprobs=5,
                num_choices=3,
                cache_prompt=False,
                extra_body={"cached_content": "cachedContents/abc"},
            ),
            tools=[],
            tool_choice="auto",
            model_info=model_info,
        )
    assert guarded_cfg == {}
    warn_text = "\n".join(r.message for r in caplog.records)
    for token in (
        "temperature",
        "top_p",
        "top_k",
        "frequency_penalty",
        "presence_penalty",
        "logprobs",
        "top_logprobs",
        "num_choices",
        "cache_prompt",
        "cached_content",
    ):
        assert token in warn_text


def test_safety_settings_all_categories_thresholds_and_sdk_validation() -> None:
    settings_list: list[SafetySettingDict] = [
        {
            "category": HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            "threshold": HarmBlockThreshold.BLOCK_LOW_AND_ABOVE,
        },
        {
            "category": HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
            "threshold": HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        },
        {
            "category": HarmCategory.HARM_CATEGORY_HARASSMENT,
            "threshold": HarmBlockThreshold.BLOCK_ONLY_HIGH,
        },
        {
            "category": HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            "threshold": HarmBlockThreshold.BLOCK_NONE,
        },
        {
            "category": HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY,
            "threshold": HarmBlockThreshold.OFF,
        },
        {
            "category": HarmCategory.HARM_CATEGORY_UNSPECIFIED,
            "threshold": HarmBlockThreshold.BLOCK_NONE,
        },
    ]
    wire = interactions_safety_settings(settings_list)
    assert len(wire) == 5
    for entry in wire:
        assert "type" in entry
        assert "category" not in entry
        inter.SafetySetting.model_validate(entry)

    assert [e["type"] for e in wire] == [
        "hate_speech",
        "dangerous_content",
        "harassment",
        "sexually_explicit",
        "civic_integrity",
    ]
    assert [e["threshold"] for e in wire] == [
        "block_low_and_above",
        "block_medium_and_above",
        "block_only_high",
        "block_none",
        "off",
    ]

    # Mapping input with image_* and jailbreak categories
    mapping_wire = interactions_safety_settings(
        {
            "HARM_CATEGORY_JAILBREAK": "OFF",
            "HARM_CATEGORY_IMAGE_HATE": "BLOCK_NONE",
            "HARM_CATEGORY_IMAGE_DANGEROUS_CONTENT": "BLOCK_ONLY_HIGH",
            "HARM_CATEGORY_IMAGE_HARASSMENT": "BLOCK_MEDIUM_AND_ABOVE",
            "HARM_CATEGORY_IMAGE_SEXUALLY_EXPLICIT": "BLOCK_LOW_AND_ABOVE",
            "HARM_CATEGORY_DANGEROUS_CONTENT": "HARM_BLOCK_THRESHOLD_UNSPECIFIED",
        }
    )
    assert len(mapping_wire) == 5
    for entry in mapping_wire:
        inter.SafetySetting.model_validate(entry)

    # Gemini Developer API (is_vertex=False): block_none -> off, omits civic_integrity & image_*
    gemini_wire = interactions_safety_settings(
        [
            {
                "category": HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY,
                "threshold": HarmBlockThreshold.BLOCK_NONE,
            },
            {
                "category": HarmCategory.HARM_CATEGORY_HARASSMENT,
                "threshold": HarmBlockThreshold.BLOCK_NONE,
            },
            {
                "category": HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                "threshold": HarmBlockThreshold.BLOCK_ONLY_HIGH,
            },
            {"type": "jailbreak", "threshold": "block_none"},
            {"type": "image_hate", "threshold": "block_low_and_above"},
        ],
        is_vertex=False,
    )
    assert gemini_wire == [
        {"type": "harassment", "threshold": "off"},
        {"type": "hate_speech", "threshold": "block_only_high"},
        {"type": "jailbreak", "threshold": "off"},
    ]


# ===========================================================================
# Group 7: Output Parsing & Server Tool Round-Trips (Arbitrary Order)
# ===========================================================================


def test_output_parsing_iterates_all_steps_never_truncated_output_text() -> None:
    interaction = inter.Interaction.model_validate(
        {
            "status": "completed",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Part 1 before tool."}],
                },
                {
                    "type": "code_execution_call",
                    "id": "ce_1",
                    "arguments": {"code": "print(37*43)", "language": "python"},
                },
                {
                    "type": "code_execution_result",
                    "call_id": "ce_1",
                    "result": "1591\n",
                    "is_error": False,
                },
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Part 2 after tool."}],
                },
            ],
        }
    )
    # Confirm SDK output_text drops Part 1, proving why we iterate steps directly
    assert "Part 1" not in (interaction.output_text or "")

    output = interactions_model_output(interaction, "gemini-4-hydrogen")
    assert "Part 1 before tool." in output.completion
    assert "Part 2 after tool." in output.completion

    content = output.message.content
    assert isinstance(content, list)
    tool_uses = [c for c in content if isinstance(c, ContentToolUse)]
    assert len(tool_uses) == 1
    assert tool_uses[0].tool_type == "code_execution"
    assert tool_uses[0].result == "1591\n"


def test_vertex_server_tool_steps_after_model_output_and_roundtrip() -> None:
    """Empirical Vertex AI ordering: google_search_call/result AFTER model_output."""
    model_info = _StubModelInfo("gemini-4-hydrogen", vertex=True)
    interaction = inter.Interaction.model_validate(
        {
            "status": "completed",
            "model": "gemini-4-hydrogen",
            "steps": [
                {"type": "thought", "signature": "sig_v"},
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Paris is the capital."}],
                },
                {
                    "type": "google_search_call",
                    "id": "gs_v1",
                    "arguments": {"queries": ["capital of France"]},
                    "signature": "sig_search",
                },
                {
                    "type": "google_search_result",
                    "call_id": "gs_v1",
                    "result": [{"search_suggestions": "Paris"}],
                },
            ],
        }
    )
    output = interactions_model_output(interaction, "gemini-4-hydrogen")
    assert output.completion == "Paris is the capital."
    assert isinstance(output.message.content, list)
    tool_uses = [c for c in output.message.content if isinstance(c, ContentToolUse)]
    assert len(tool_uses) == 1
    assert tool_uses[0].tool_type == "web_search"
    assert tool_uses[0].name == "google_search"

    # Round-trip back to wire steps preserves raw server tool steps and signatures
    replayed, _ = interactions_input_steps([output.message], model_info)
    assert [s["type"] for s in replayed] == [
        "thought",
        "model_output",
        "google_search_call",
        "google_search_result",
    ]
    assert replayed[2]["signature"] == "sig_search"


def test_output_parsing_all_server_tools_unknown_step_and_multimodal_output() -> None:
    interaction = inter.Interaction.model_validate(
        {
            "status": "completed",
            "model": "gemini-4-neon",
            "steps": [
                {
                    "type": "mcp_server_tool_call",
                    "id": "m1",
                    "name": "list_issues",
                    "server_name": "github",
                    "arguments": {"repo": "inspect_ai"},
                },
                {
                    "type": "mcp_server_tool_result",
                    "call_id": "m1",
                    "name": "list_issues",
                    "server_name": "github",
                    "result": "3 open issues",
                },
                {
                    "type": "url_context_call",
                    "id": "u1",
                    "arguments": {"urls": ["https://example.com"]},
                },
                {
                    "type": "url_context_result",
                    "call_id": "u1",
                    "result": [{"url": "https://example.com", "status": "success"}],
                },
                {
                    "type": "google_maps_call",
                    "id": "gm1",
                    "arguments": {"queries": ["coffee near me"]},
                },
                {
                    "type": "google_maps_result",
                    "call_id": "gm1",
                    "result": [{"places": [{"name": "Cafe"}]}],
                },
                {"type": "file_search_call", "id": "fs1"},
                {"type": "file_search_result", "call_id": "fs1"},
                {
                    "type": "retrieval_call",
                    "id": "r1",
                    "arguments": {"queries": ["policy"]},
                },
                {"type": "retrieval_result", "call_id": "r1"},
                {"type": "future_unknown_step", "payload": 123},
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "image",
                            "data": _TINY_PNG_B64,
                            "mime_type": "image/png",
                        },
                        {
                            "type": "audio",
                            "data": _TINY_WAV_B64,
                            "mime_type": "audio/wav",
                        },
                        {
                            "type": "video",
                            "uri": "gs://bucket/out.mp4",
                            "mime_type": "video/mp4",
                        },
                        {"type": "future_unknown_content", "foo": "bar"},
                    ],
                },
            ],
        }
    )
    output = interactions_model_output(interaction, "gemini-4-neon")
    content = output.message.content
    assert isinstance(content, list)

    tool_uses = [c for c in content if isinstance(c, ContentToolUse)]
    assert [(t.name, t.tool_type, t.context) for t in tool_uses] == [
        ("list_issues", "mcp_call", "github"),
        ("url_context", "web_search", None),
        ("google_maps", "web_search", None),
        ("file_search", "web_search", None),
        ("retrieval", "web_search", None),
    ]
    assert any(isinstance(c, ContentImage) for c in content)
    assert any(isinstance(c, ContentAudio) for c in content)
    assert any(isinstance(c, ContentVideo) for c in content)


# ===========================================================================
# Group 8: UTF-8 Multi-Byte Citations & Annotations
# ===========================================================================


def test_utf8_byte_offset_to_char_offset_edge_cases() -> None:
    # ASCII
    assert utf8_byte_offset_to_char_offset("hello world", 6) == 6
    # 2-byte Latin ("é" is 2 bytes)
    latin = "café résumé"
    assert utf8_byte_offset_to_char_offset(latin, len("café ".encode("utf-8"))) == 5
    # 3-byte CJK ("東京" = 6 bytes, 2 chars)
    cjk = "東京の天気は晴れ"
    assert utf8_byte_offset_to_char_offset(cjk, 6) == 2
    assert utf8_byte_offset_to_char_offset(cjk, 15) == 5
    # Mid-codepoint offsets inside 3-byte CJK char never raise UnicodeDecodeError
    assert utf8_byte_offset_to_char_offset(cjk, 1) == 0
    assert utf8_byte_offset_to_char_offset(cjk, 2) == 0
    assert utf8_byte_offset_to_char_offset(cjk, 4) == 1

    # 4-byte emoji ("🚀" = 4 bytes, 1 char)
    emoji = "Hi 🚀🌍 world!"
    start_world_byte = len("Hi 🚀🌍 ".encode("utf-8"))
    assert utf8_byte_offset_to_char_offset(emoji, start_world_byte) == 6
    # Mid-codepoint inside 4-byte emoji
    assert utf8_byte_offset_to_char_offset(emoji, 5) == 3

    # Clamping boundaries
    assert utf8_byte_offset_to_char_offset(emoji, -10) == 0
    assert utf8_byte_offset_to_char_offset(emoji, 0) == 0
    assert utf8_byte_offset_to_char_offset(emoji, 9999) == len(emoji)
    assert utf8_byte_offset_to_char_offset("", 5) == 0


def test_citations_url_place_file_and_ignored_annotations() -> None:
    text = "Visit 東京 🚀 cafe today."
    tokyo_start = len("Visit ".encode("utf-8"))
    tokyo_end = len("Visit 東京".encode("utf-8"))
    cafe_start = len("Visit 東京 🚀 ".encode("utf-8"))
    cafe_end = len("Visit 東京 🚀 cafe".encode("utf-8"))

    annotations = [
        inter.URLCitation(
            start_index=tokyo_start,
            end_index=tokyo_end,
            url="https://tokyo.example.jp",
            title="Tokyo Guide",
        ),
        inter.URLCitation(url="https://no-range.example.com", title="No Range"),
        inter.PlaceCitation(
            start_index=cafe_start,
            end_index=cafe_end,
            name="Blue Bottle",
            place_id="ChIJ123",
            url="https://maps.google.com/?cid=123",
            review_snippets=[
                inter.ReviewSnippet(
                    review_id="r1", title="Great coffee", url="https://rev"
                )
            ],
        ),
        inter.PlaceCitation(
            name="Hidden Gem",
            place_id="ChIJ456",
        ),
        inter.FileCitation(
            start_index=0,
            end_index=5,
            document_uri="gs://bucket/report.pdf",
            file_name="report.pdf",
            source="knowledge_base",
            page_number=3,
            custom_metadata={"section": "intro"},
        ),
        inter.SpeechAnnotation(start_index=0, end_index=5, speaker="S1", style="calm"),
        inter.WordInfo(start_index=0, end_index=5, text="Visit"),
        inter.UnknownAnnotation(raw={"type": "future_ann", "x": 1}),
    ]

    citations = interactions_citations_from_annotations(text, annotations)
    assert citations is not None
    assert len(citations) == 5

    # 1. URLCitation with multi-byte range
    c0 = citations[0]
    assert isinstance(c0, UrlCitation)
    assert c0.url == "https://tokyo.example.jp"
    assert c0.cited_text == (6, 8)
    assert text[c0.cited_text[0] : c0.cited_text[1]] == "東京"

    # 2. URLCitation without indices
    c1 = citations[1]
    assert isinstance(c1, UrlCitation)
    assert c1.cited_text is None

    # 3. PlaceCitation with URL -> UrlCitation + internal metadata
    c2 = citations[2]
    assert isinstance(c2, UrlCitation)
    assert c2.title == "Blue Bottle"
    assert c2.cited_text == (11, 15)
    assert text[c2.cited_text[0] : c2.cited_text[1]] == "cafe"
    assert c2.internal is not None
    assert c2.internal["place_id"] == "ChIJ123"
    assert isinstance(c2.internal["review_snippets"], list)

    # 4. PlaceCitation without URL -> ContentCitation
    c3 = citations[3]
    assert isinstance(c3, ContentCitation)
    assert c3.title == "Hidden Gem"
    assert c3.internal == {"place_id": "ChIJ456", "name": "Hidden Gem"}

    # 5. FileCitation -> DocumentCitation with 0-based page range
    c4 = citations[4]
    assert isinstance(c4, DocumentCitation)
    assert c4.title == "report.pdf"
    assert c4.range == DocumentRange(type="page", start_index=2, end_index=2)
    assert c4.internal is not None
    assert c4.internal["document_uri"] == "gs://bucket/report.pdf"
    assert c4.internal["page_number"] == 3
    assert c4.internal["custom_metadata"] == {"section": "intro"}


# ===========================================================================
# Group 9: Locked M1 Usage Formula & input_context_tokens
# ===========================================================================


@pytest.mark.parametrize(
    ("raw_usage", "expected"),
    [
        # Gemini API Hydrogen Turn 1 (empirical probe_results.json)
        (
            inter.Usage(
                total_input_tokens=69,
                initial_input_tokens=69,
                total_cached_tokens=0,
                total_output_tokens=8,
                total_thought_tokens=135,
                total_tool_use_tokens=0,
                total_tokens=212,
            ),
            ModelUsage(
                input_tokens=69,
                output_tokens=143,
                total_tokens=212,
                input_tokens_cache_read=None,
                reasoning_tokens=135,
            ),
        ),
        # Vertex AI Hydrogen Turn 1 with None coalescing
        (
            inter.Usage(
                total_input_tokens=69,
                total_cached_tokens=None,
                total_output_tokens=8,
                total_thought_tokens=83,
                total_tool_use_tokens=None,
                total_tokens=160,
            ),
            ModelUsage(
                input_tokens=69,
                output_tokens=91,
                total_tokens=160,
                input_tokens_cache_read=None,
                reasoning_tokens=83,
            ),
        ),
        # Vertex AI Hydrogen warm cache hit (empirical probe_results.json E2)
        (
            inter.Usage(
                total_input_tokens=18347,
                initial_input_tokens=18347,
                total_cached_tokens=16293,
                total_output_tokens=19,
                total_thought_tokens=122,
                total_tool_use_tokens=0,
                total_tokens=18488,
            ),
            ModelUsage(
                input_tokens=2054,
                output_tokens=141,
                total_tokens=18488,
                input_tokens_cache_read=16293,
                reasoning_tokens=122,
            ),
        ),
        # Gemini API live code_execution tool-use tokens (empirical M1 Challenger)
        (
            inter.Usage(
                total_input_tokens=230,
                total_cached_tokens=0,
                total_output_tokens=48,
                total_thought_tokens=52,
                total_tool_use_tokens=324,
                total_tokens=654,
            ),
            ModelUsage(
                input_tokens=554,
                output_tokens=100,
                total_tokens=654,
                input_tokens_cache_read=None,
                reasoning_tokens=52,
            ),
        ),
        # Combined cache hit + tool_use_tokens (plain dict input)
        (
            {
                "total_input_tokens": 1000,
                "total_cached_tokens": 400,
                "total_tool_use_tokens": 150,
                "total_output_tokens": 50,
                "total_thought_tokens": 25,
                "total_tokens": 1225,
            },
            ModelUsage(
                input_tokens=750,
                output_tokens=75,
                total_tokens=1225,
                input_tokens_cache_read=400,
                reasoning_tokens=25,
            ),
        ),
        # Defensive clamp when cached > total_input_tokens
        (
            {
                "total_input_tokens": 100,
                "total_cached_tokens": 150,
                "total_tool_use_tokens": 10,
                "total_output_tokens": 20,
                "total_thought_tokens": 5,
                "total_tokens": 135,
            },
            ModelUsage(
                input_tokens=10,
                output_tokens=25,
                total_tokens=135,
                input_tokens_cache_read=150,
                reasoning_tokens=5,
            ),
        ),
    ],
)
def test_locked_usage_formula(raw_usage: Any, expected: ModelUsage) -> None:
    assert interactions_usage_to_model_usage(raw_usage) == expected


def test_usage_none_and_input_context_tokens_precedence() -> None:
    assert interactions_usage_to_model_usage(None) is None
    assert interactions_usage_to_model_usage(UNSET) is None

    interaction = inter.Interaction(
        status="completed",
        model="gemini-4-hydrogen",
        usage=inter.Usage(
            initial_input_tokens=500,
            total_input_tokens=900,
            total_output_tokens=20,
            total_thought_tokens=10,
            total_tokens=930,
        ),
    )
    # Uses initial_input_tokens when first_hop_input_tokens is None
    out_initial = interactions_model_output(interaction, "gemini-4-hydrogen")
    assert out_initial.input_context_tokens == 500

    # Explicit first_hop_input_tokens overrides
    out_hop = interactions_model_output(
        interaction, "gemini-4-hydrogen", first_hop_input_tokens=450
    )
    assert out_hop.input_context_tokens == 450

    # Falls back to total_input_tokens when initial_input_tokens is None
    interaction_no_initial = inter.Interaction(
        status="completed",
        usage=inter.Usage(total_input_tokens=321, total_tokens=350),
    )
    out_fallback = interactions_model_output(
        interaction_no_initial, "gemini-4-hydrogen"
    )
    assert out_fallback.input_context_tokens == 321


# ===========================================================================
# Group 10: All 10 InteractionStatus Literals, StopDetails, response_id & Metadata
# ===========================================================================


@pytest.mark.parametrize(
    ("status", "has_tool_calls", "expected_reason"),
    [
        ("completed", False, "stop"),
        ("completed", True, "tool_calls"),
        ("requires_action", True, "tool_calls"),
        ("requires_action", False, "tool_calls"),
        ("incomplete", False, "max_tokens"),
        ("budget_exceeded", False, "max_tokens"),
        ("requires_continuation", False, "max_tokens"),
        ("failed", False, "unknown"),
        ("cancelled", False, "unknown"),
        ("in_progress", False, "unknown"),
        ("queued", False, "unknown"),
        ("idle", False, "unknown"),
    ],
)
def test_all_ten_interaction_statuses(
    status: str, has_tool_calls: bool, expected_reason: str
) -> None:
    assert (
        interactions_status_to_stop_reason(status, has_tool_calls=has_tool_calls)
        == expected_reason
    )


def test_error_stop_reasons_and_model_output_step_error() -> None:
    safety_interaction = inter.Interaction(
        status="failed",
        errors=[inter.Error(code="safety", message="Blocked by safety policy")],
    )
    out_safety = interactions_model_output(safety_interaction, "gemini-4-hydrogen")
    assert out_safety.stop_reason == "content_filter"
    assert out_safety.error == "Blocked by safety policy"
    assert out_safety.choices[0].stop_details is not None
    assert out_safety.choices[0].stop_details.type == "safety"
    assert out_safety.choices[0].stop_details.category == "safety"

    ctx_interaction = inter.Interaction.model_validate(
        {
            "status": "failed",
            "steps": [
                {
                    "type": "model_output",
                    "error": {
                        "code": 3,
                        "message": "Prompt exceeds context_length limit",
                    },
                }
            ],
        }
    )
    out_ctx = interactions_model_output(ctx_interaction, "gemini-4-hydrogen")
    assert out_ctx.stop_reason == "model_length"
    details = interactions_stop_details(ctx_interaction)
    assert details is not None
    assert details.type == "3"
    assert details.explanation == "Prompt exceeds context_length limit"

    # Generic failed & cancelled emit StopDetails
    cancelled = inter.Interaction(status="cancelled")
    choices = interactions_chat_choices(cancelled, "gemini-4-hydrogen")
    assert choices[0].stop_reason == "unknown"
    assert choices[0].stop_details is not None
    assert choices[0].stop_details.type == "cancelled"


def test_response_id_normalization_and_full_json_serializable_metadata() -> None:
    # store=False non-streaming returns id="" -> normalized to None
    empty_id = inter.Interaction(status="completed", id="")
    out_empty = interactions_model_output(empty_id, "gemini-4-hydrogen")
    assert out_empty.response_id is None
    assert out_empty.metadata is not None
    assert "interaction_id" not in out_empty.metadata

    # store=False streaming returns id=None -> normalized to None
    none_id = inter.Interaction.model_validate({"status": "completed", "id": None})
    out_none = interactions_model_output(none_id, "gemini-4-hydrogen")
    assert out_none.response_id is None

    # Full stateful Turn 2 response with extra usage wire fields & missing server previous_interaction_id
    full = inter.Interaction.model_validate(
        {
            "id": "v1_abc123",
            "status": "completed",
            "model": "gemini-4-hydrogen",
            "previous_interaction_id": None,
            "continuation_ids": ["cont_1", "cont_2"],
            "service_tier": "standard",
            "created": "2026-11-25T02:00:00Z",
            "updated": "2026-11-25T02:00:02Z",
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Remembered 42."}],
                }
            ],
            "usage": {
                "total_input_tokens": 69,
                "initial_input_tokens": 69,
                "total_cached_tokens": 0,
                "total_output_tokens": 8,
                "total_thought_tokens": 135,
                "total_tool_use_tokens": 0,
                "total_tokens": 212,
                "input_tokens_by_modality": [{"modality": "text", "tokens": 69}],
                "output_tokens_by_modality": [{"modality": "text", "tokens": 8}],
                "grounding_tool_count": [
                    {"type": "google_search", "count": 1, "search_query_count": 2}
                ],
                "model_invocation_token_counts": [
                    {"prompt_tokens_details": [{"modality": "text", "tokens": 69}]}
                ],
            },
        }
    )
    output = interactions_model_output(
        full,
        "gemini-4-hydrogen",
        request_previous_interaction_id="v1_turn1_id",
    )

    assert output.response_id == "v1_abc123"
    assert output.message.metadata == {INTERACTIONS_RESPONSE_ID_KEY: "v1_abc123"}
    assert output.metadata is not None
    assert output.metadata["interaction_id"] == "v1_abc123"
    assert output.metadata["status"] == "completed"
    # Fallback to request_previous_interaction_id when server echoes None
    assert output.metadata["previous_interaction_id"] == "v1_turn1_id"
    assert output.metadata["continuation_ids"] == ["cont_1", "cont_2"]
    assert output.metadata["service_tier"] == "standard"
    assert output.metadata["created"] == "2026-11-25T02:00:00Z"
    assert output.metadata["updated"] == "2026-11-25T02:00:02Z"
    usage_details = output.metadata["usage_details"]
    assert usage_details["initial_input_tokens"] == 69
    assert usage_details["input_tokens_by_modality"] == [
        {"modality": "text", "tokens": 69}
    ]
    assert usage_details["grounding_tool_count"] == [
        {"type": "google_search", "count": 1, "search_query_count": 2}
    ]
    assert usage_details["model_invocation_token_counts"] == [
        {"prompt_tokens_details": [{"modality": "text", "tokens": 69}]}
    ]

    # Entire ModelOutput must serialize cleanly to JSON with zero UNSET_SENTINEL
    dumped_json = json.dumps(output.model_dump(mode="json"))
    assert UNSET_SENTINEL not in dumped_json


def test_additional_edge_cases_orphan_server_tool_errors_and_boundaries(
    caplog: pytest.LogCaptureFixture,
) -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")

    # 1. Orphan server tool result step + server tool is_error=True + ModelOutput citations end-to-end
    text = "東京 is great."
    tokyo_end = len("東京".encode("utf-8"))
    interaction = inter.Interaction.model_validate(
        {
            "status": "completed",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "code_execution_call",
                    "id": "ce_err",
                    "arguments": {"code": "1/0", "language": "python"},
                },
                {
                    "type": "code_execution_result",
                    "call_id": "ce_err",
                    "result": "ZeroDivisionError",
                    "is_error": True,
                },
                {
                    "type": "google_search_result",
                    "call_id": "orphan_1",
                    "result": [{"search_suggestions": "Tokyo"}],
                },
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": text,
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "start_index": 0,
                                    "end_index": tokyo_end,
                                    "url": "https://tokyo.jp",
                                    "title": "Tokyo",
                                }
                            ],
                        }
                    ],
                },
            ],
        }
    )
    out = interactions_model_output(interaction, "gemini-4-hydrogen")
    assert isinstance(out.message.content, list)
    tool_uses = [c for c in out.message.content if isinstance(c, ContentToolUse)]
    assert len(tool_uses) == 2
    assert tool_uses[0].tool_type == "code_execution"
    assert tool_uses[0].error == "ZeroDivisionError"
    assert tool_uses[1].tool_type == "web_search"
    assert tool_uses[1].id == "orphan_1"

    text_blocks = [c for c in out.message.content if isinstance(c, ContentText)]
    assert len(text_blocks) == 1
    assert text_blocks[0].citations is not None
    assert isinstance(text_blocks[0].citations[0], UrlCitation)
    assert text_blocks[0].citations[0].cited_text == (0, 2)

    # 2. Empty dict interaction yields metadata=None (not {})
    empty_out = interactions_model_output({}, "gemini-4-hydrogen")
    assert empty_out.metadata is None
    assert empty_out.response_id is None
    assert empty_out.usage is None

    # 3. reasoning_effort="none" on thinking-only model warns & omits thinking_level;
    #    boundary sampling values [0.0, 2.0] and [0.0, 1.0] pass, negative values warn & omit.
    with caplog.at_level(logging.WARNING):
        cfg_none, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort="none", temperature=-0.1, top_p=-0.2),
            tools=[],
            tool_choice="auto",
            model_info=model_info,
        )
    assert "thinking_level" not in cfg_none
    assert "temperature" not in cfg_none
    assert "top_p" not in cfg_none
    warn_text = "\n".join(r.message for r in caplog.records)
    assert "cannot be disabled" in warn_text
    assert "temperature" in warn_text
    assert "top_p" in warn_text

    cfg_bounds_lo, _ = interactions_generation_config(
        GenerateConfig(temperature=0.0, top_p=0.0),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert cfg_bounds_lo == {"temperature": 0.0, "top_p": 0.0}

    cfg_bounds_hi, _ = interactions_generation_config(
        GenerateConfig(temperature=2.0, top_p=1.0),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert cfg_bounds_hi == {"temperature": 2.0, "top_p": 1.0}

    # 4. SafetySetting with method preserved & validated
    safety_with_method = interactions_safety_settings(
        [
            {
                "category": HarmCategory.HARM_CATEGORY_HARASSMENT,
                "threshold": HarmBlockThreshold.BLOCK_ONLY_HIGH,
                "method": HarmBlockMethod.PROBABILITY,
            }
        ]
    )
    assert safety_with_method == [
        {
            "type": "harassment",
            "threshold": "block_only_high",
            "method": "probability",
        }
    ]
    inter.SafetySetting.model_validate(safety_with_method[0])


# ===========================================================================
# Group 11: Iteration 2 Surgical Bug-Fix Regressions & Edge Cases
# ===========================================================================


@pytest.mark.parametrize("tool_name", ["file_search", "url_context", "google_maps"])
def test_client_tool_names_not_hijacked_without_explicit_options(
    tool_name: str,
) -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    plain_tool = ToolInfo(
        name=tool_name,
        description=f"Client function named {tool_name}",
        parameters=ToolParams(
            properties={"query": JSONSchema(type="string")},
            required=["query"],
        ),
        options=None,
    )
    wire = interactions_tools([plain_tool], model_info)
    assert len(wire) == 1
    assert wire[0]["type"] == "function"
    assert wire[0]["name"] == tool_name
    assert wire[0]["parameters"]["required"] == ["query"]
    assert not is_interactions_native_tool_configured([plain_tool], model_info)
    inter.Function.model_validate(wire[0])


def test_explicit_server_tool_options_work_and_gate_on_gemini_version() -> None:
    g4 = _StubModelInfo("gemini-4-hydrogen")
    g15 = _StubModelInfo("gemini-1.5-pro")

    tools = [
        ToolInfo(
            name="custom_url_tool",
            description="URL context via options",
            options={"type": "url_context"},
        ),
        ToolInfo(
            name="custom_fs_tool",
            description="File search via nested options",
            options={"file_search": {"file_search_store_names": ["stores/a"]}},
        ),
        ToolInfo(
            name="custom_maps_tool",
            description="Google Maps via nested options",
            options={"google_maps": {"enable_widget": True}},
        ),
    ]

    wire_g4 = interactions_tools(tools, g4)
    assert [t["type"] for t in wire_g4] == [
        "url_context",
        "file_search",
        "google_maps",
    ]
    assert wire_g4[1]["file_search_store_names"] == ["stores/a"]
    assert wire_g4[2]["enable_widget"] is True
    assert is_interactions_native_tool_configured(tools, g4)

    # Gemini 1.5 does not support built-in server tools -> falls back to client functions
    wire_g15 = interactions_tools(tools, g15)
    assert [t["type"] for t in wire_g15] == ["function", "function", "function"]


def test_stateful_chaining_rejects_foreign_ids_unstored_turns_and_empty_slices() -> (
    None
):
    # (a) Foreign provider response_id is never hijacked as an Interactions ID
    foreign_msgs: list[ChatMessage] = [
        ChatMessageUser(content="Turn 1"),
        ChatMessageAssistant(
            content="Reply from GPT",
            model="gpt-5",
            metadata={"response_id": "resp_openai_999"},
        ),
        ChatMessageUser(content="Turn 2"),
    ]
    assert find_previous_interaction_id(foreign_msgs) == (None, None)
    chain_foreign = resolve_stateful_chain(foreign_msgs)
    assert chain_foreign.previous_interaction_id is None
    assert chain_foreign.resumed_from_index is None
    assert len(chain_foreign.messages) == 3

    # Foreign model is rejected even if metadata contains interaction_id
    foreign_int_id_msgs: list[ChatMessage] = [
        ChatMessageUser(content="Turn 1"),
        ChatMessageAssistant(
            content="Reply from Claude",
            model="anthropic/claude-sonnet-4-5",
            metadata={"interaction_id": "int_foreign_1"},
        ),
        ChatMessageUser(content="Turn 2"),
    ]
    assert find_previous_interaction_id(foreign_int_id_msgs) == (None, None)

    # Generic response_id alone is never treated as an Interactions ID even on Gemini
    generic_resp_msgs: list[ChatMessage] = [
        ChatMessageUser(content="Turn 1"),
        ChatMessageAssistant(
            content="Reply",
            model="gemini-4-hydrogen",
            metadata={"response_id": "resp_generic_1"},
        ),
        ChatMessageUser(content="Turn 2"),
    ]
    assert find_previous_interaction_id(generic_resp_msgs) == (None, None)

    # (b) Unstored intermediate assistant turn forces full stateless replay
    unstored_intermediate: list[ChatMessage] = [
        ChatMessageUser(content="u1"),
        ChatMessageAssistant(
            content="a1",
            model="gemini-4-hydrogen",
            metadata={INTERACTIONS_RESPONSE_ID_KEY: "int_1"},
        ),
        ChatMessageUser(content="u2"),
        ChatMessageAssistant(content="a2", metadata=None),
        ChatMessageUser(content="u3"),
    ]
    chain_unstored = resolve_stateful_chain(unstored_intermediate)
    assert chain_unstored.previous_interaction_id is None
    assert chain_unstored.resumed_from_index is None
    assert len(chain_unstored.messages) == len(unstored_intermediate)

    # (c) Stored assistant as final message falls back to full replay (never empty slice)
    trailing_assistant: list[ChatMessage] = [
        ChatMessageUser(content="u1"),
        ChatMessageAssistant(
            content="a1",
            model="gemini-4-hydrogen",
            metadata={INTERACTIONS_RESPONSE_ID_KEY: "int_1"},
        ),
    ]
    chain_trailing = resolve_stateful_chain(trailing_assistant)
    assert chain_trailing.previous_interaction_id is None
    assert chain_trailing.resumed_from_index is None
    assert len(chain_trailing.messages) == 2

    # Stored assistant followed only by a system message also avoids empty step slice
    trailing_system_only: list[ChatMessage] = [
        *trailing_assistant,
        ChatMessageSystem(content="Extra system note"),
    ]
    chain_sys_only = resolve_stateful_chain(trailing_system_only)
    assert chain_sys_only.previous_interaction_id is None
    assert len(chain_sys_only.messages) == 3


def test_resolve_store_mode_vertex_background_mixed_turn_disables_both(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mixed_steps: list[dict[str, Any]] = [
        {"type": "user_input", "content": [{"type": "text", "text": "hi"}]},
        {"type": "model_output", "content": [{"type": "text", "text": "calling"}]},
        {"type": "function_call", "id": "c1", "name": "f", "arguments": {}},
        {
            "type": "function_result",
            "call_id": "c1",
            "name": "f",
            "result": "ok",
            "is_error": False,
        },
    ]
    with caplog.at_level(logging.WARNING):
        resolved = resolve_store_mode(
            interactions_store=None,
            background=True,
            previous_interaction_id=None,
            steps=mixed_steps,
            is_vertex=True,
        )
    assert resolved.store is False
    assert resolved.background is False
    assert resolved.previous_interaction_id is None
    assert resolved.fallback_reason == "vertex_mixed_assistant_turn"
    assert any("disabling background=True" in r.message for r in caplog.records)


def test_safety_decision_stripped_on_parse_and_acknowledged_on_replay() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")

    # 1. Parsing strips safety_decision from both computer_use anchor args and non-computer ToolCall.arguments
    interaction = inter.Interaction.model_validate(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "function_call",
                    "id": "cu_sd",
                    "name": "click_at",
                    "arguments": {
                        "x": 100,
                        "y": 200,
                        "safety_decision": {"decision": "require_confirmation"},
                    },
                },
                {
                    "type": "function_call",
                    "id": "fn_sd",
                    "name": "delete_file",
                    "arguments": {
                        "path": "/tmp/x",
                        "safety_decision": {"decision": "require_confirmation"},
                    },
                },
            ],
        }
    )
    out = interactions_model_output(interaction, "gemini-4-hydrogen", computer_use=True)
    assert out.message.tool_calls is not None
    assert len(out.message.tool_calls) == 2
    assert "safety_decision" not in out.message.tool_calls[0].arguments
    assert out.message.tool_calls[1].arguments == {"path": "/tmp/x"}
    assert isinstance(out.message.content, list)
    cu_anchor = next(
        c
        for c in out.message.content
        if isinstance(c, ContentReasoning)
        and isinstance(c.internal, dict)
        and GEMINI_COMPUTER_ARGS_KEY in c.internal
    )
    assert isinstance(cu_anchor.internal, dict)
    cu_args = cu_anchor.internal[GEMINI_COMPUTER_ARGS_KEY]
    assert isinstance(cu_args, dict)
    assert "safety_decision" not in cu_args
    assert cu_args == {"x": 100, "y": 200}

    # 2. Replay acknowledges string (ok + error) and multimodal list results when call has safety_decision
    replayed_steps, _ = interactions_input_steps(
        [
            ChatMessageUser(content="Run sensitive tools"),
            ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(
                        id="sd_ok",
                        function="delete_file",
                        arguments={
                            "path": "/x",
                            "safety_decision": {"decision": "require_confirmation"},
                        },
                    ),
                    ToolCall(
                        id="sd_err",
                        function="delete_file",
                        arguments={
                            "path": "/y",
                            "safety_decision": {"decision": "require_confirmation"},
                        },
                    ),
                    ToolCall(
                        id="sd_img",
                        function="screenshot_tool",
                        arguments={
                            "safety_decision": {"decision": "require_confirmation"},
                        },
                    ),
                ],
            ),
            ChatMessageTool(
                tool_call_id="sd_ok",
                function="delete_file",
                content="deleted",
            ),
            ChatMessageTool(
                tool_call_id="sd_err",
                function="delete_file",
                content="",
                error=ToolCallError("unknown", "denied"),
            ),
            ChatMessageTool(
                tool_call_id="sd_img",
                function="screenshot_tool",
                content=[
                    ContentText(text="captured"),
                    ContentImage(image=_TINY_PNG_URI),
                ],
            ),
        ],
        model_info,
    )
    fr_steps = [s for s in replayed_steps if s["type"] == "function_result"]
    assert len(fr_steps) == 3
    assert fr_steps[0]["result"] == {
        "output": "deleted",
        "safety_acknowledgement": "true",
    }
    assert fr_steps[1]["result"] == {
        "error": "denied",
        "safety_acknowledgement": "true",
    }
    assert isinstance(fr_steps[2]["result"], list)
    assert any(
        isinstance(item, dict)
        and item.get("type") == "text"
        and "safety_acknowledgement" in str(item.get("text", ""))
        for item in fr_steps[2]["result"]
    )
    for fr in fr_steps:
        inter.FunctionResultStep.model_validate(fr)

    # 2b. Dict tool result receives safety_acknowledgement="true" (and Vertex empty-list sanitization)
    dict_steps: list[dict[str, Any]] = [
        {
            "type": "function_call",
            "id": "sd_dict",
            "name": "custom_fn",
            "arguments": {"safety_decision": {"decision": "require_confirmation"}},
        },
        {
            "type": "function_result",
            "call_id": "sd_dict",
            "name": "custom_fn",
            "result": {"status": "ok"},
            "is_error": False,
        },
    ]
    _acknowledge_safety_decisions_in_steps(dict_steps, is_vertex=False)
    assert dict_steps[1]["result"] == {
        "status": "ok",
        "safety_acknowledgement": "true",
    }
    inter.FunctionResultStep.model_validate(dict_steps[1])

    vertex_dict_steps: list[dict[str, Any]] = [
        {
            "type": "function_call",
            "id": "sd_vdict",
            "name": "custom_fn",
            "arguments": {"safety_decision": {"decision": "require_confirmation"}},
        },
        {
            "type": "function_result",
            "call_id": "sd_vdict",
            "name": "custom_fn",
            "result": {"items": []},
            "is_error": False,
        },
    ]
    _acknowledge_safety_decisions_in_steps(vertex_dict_steps, is_vertex=True)
    assert isinstance(vertex_dict_steps[1]["result"], str)
    assert json.loads(vertex_dict_steps[1]["result"]) == {
        "items": [],
        "safety_acknowledgement": "true",
    }

    # 3. No cross-turn leakage: unanswered Turn 1 safety_decision does not match Turn 2 tool result
    cross_turn_steps, _ = interactions_input_steps(
        [
            ChatMessageUser(content="Turn 1"),
            ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(
                        id="t1_call",
                        function="shared_fn",
                        arguments={
                            "safety_decision": {"decision": "require_confirmation"}
                        },
                    )
                ],
            ),
            ChatMessageUser(content="Never mind, Turn 2"),
            ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(id="t2_call", function="shared_fn", arguments={"x": 1})
                ],
            ),
            ChatMessageTool(
                tool_call_id="",
                function="shared_fn",
                content="turn2_ok",
            ),
        ],
        model_info,
    )
    turn2_fr = [s for s in cross_turn_steps if s["type"] == "function_result"][0]
    assert turn2_fr["result"] == "turn2_ok"


def test_citations_proto3_omitted_start_index_and_bool_guard() -> None:
    # Proto3 omits start_index when it is 0
    ann_ascii = [
        inter.URLCitation(
            start_index=None,
            end_index=5,
            url="https://example.com",
            title="Ex",
        )
    ]
    c_ascii = interactions_citations_from_annotations("Hello world", ann_ascii)
    assert c_ascii is not None
    assert len(c_ascii) == 1
    assert isinstance(c_ascii[0], UrlCitation)
    assert c_ascii[0].cited_text == (0, 5)

    # Multi-byte UTF-8 text starting at omitted byte 0
    text_utf8 = "東京 is great."
    ann_utf8 = [
        inter.URLCitation(
            start_index=None,
            end_index=len("東京".encode("utf-8")),
            url="https://tokyo.example.jp",
            title="Tokyo",
        )
    ]
    c_utf8 = interactions_citations_from_annotations(text_utf8, ann_utf8)
    assert c_utf8 is not None
    assert isinstance(c_utf8[0], UrlCitation)
    assert c_utf8[0].cited_text == (0, 2)
    assert text_utf8[c_utf8[0].cited_text[0] : c_utf8[0].cited_text[1]] == "東京"

    # bool values must never be accepted as int byte offsets
    bool_anns: list[dict[str, Any]] = [
        {
            "type": "url_citation",
            "start_index": True,
            "end_index": False,
            "url": "https://a.example",
        },
        {
            "type": "url_citation",
            "start_index": True,
            "end_index": 5,
            "url": "https://b.example",
        },
        {
            "type": "url_citation",
            "start_index": 0,
            "end_index": True,
            "url": "https://c.example",
        },
    ]
    c_bool = interactions_citations_from_annotations("Hello world", bool_anns)
    assert c_bool is not None
    assert len(c_bool) == 3
    for cit in c_bool:
        assert isinstance(cit, UrlCitation)
        assert cit.cited_text is None


def test_gemini_2_5_and_2_0_thinking_level_and_summaries_gating(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Gemini 2.5 omits thinking_level with warning, keeps thinking_summaries
    g25 = _StubModelInfo("gemini-2.5-pro")
    with caplog.at_level(logging.WARNING):
        cfg_25, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort="high", reasoning_summary="detailed"),
            tools=[],
            tool_choice="auto",
            model_info=g25,
        )
    assert "thinking_level" not in cfg_25
    assert cfg_25["thinking_summaries"] == "auto"
    assert any("does not support thinking_level" in r.message for r in caplog.records)

    # Non-thinking Gemini 2.0 omits BOTH thinking_level and thinking_summaries with warnings
    caplog.clear()
    g20 = _StubModelInfo("gemini-2.0-flash")
    with caplog.at_level(logging.WARNING):
        cfg_20, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort="low", reasoning_summary="detailed"),
            tools=[],
            tool_choice="auto",
            model_info=g20,
        )
    assert "thinking_level" not in cfg_20
    assert "thinking_summaries" not in cfg_20
    warn_text = "\n".join(r.message for r in caplog.records)
    assert "thinking_level" in warn_text
    assert "thinking_summaries" in warn_text


def test_legacy_multi_segment_distinct_anchor_signature_preserved() -> None:
    g3 = _StubModelInfo("gemini-3-pro-preview")
    msg = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="sig_thought_1",
                signature="sig_thought_1",
                summary="Initial thought",
                redacted=True,
                internal={INTERACTIONS_THOUGHT_KEY: True},
            ),
            ContentText(text="Checking."),
            ContentReasoning(
                reasoning="sig_call_2",
                redacted=True,
                internal={
                    GEMINI_FUNCTION_CALL_ID_KEY: "call_1",
                    GEMINI_FUNCTION_KEY: "get_weather",
                },
            ),
            ContentReasoning(
                reasoning="sig_call_2",
                redacted=True,
                internal={
                    GEMINI_FUNCTION_CALL_ID_KEY: "call_2",
                    GEMINI_FUNCTION_KEY: "get_time",
                },
            ),
        ],
        tool_calls=[
            ToolCall(id="call_1", function="get_weather", arguments={"city": "NYC"}),
            ToolCall(id="call_2", function="get_time", arguments={"tz": "UTC"}),
        ],
        model="gemini-3-pro-preview",
    )
    steps, _ = interactions_input_steps([ChatMessageUser(content="hi"), msg], g3)
    assert [s["type"] for s in steps] == [
        "user_input",
        "thought",
        "model_output",
        "thought",
        "function_call",
        "function_call",
    ]
    thought_sigs = [s.get("signature") for s in steps if s["type"] == "thought"]
    # Distinct anchor sig_call_2 preserved, and NOT duplicated onto parallel call_2
    assert thought_sigs == ["sig_thought_1", "sig_call_2"]


def test_compacted_content_tool_use_replaces_result_without_mutating_internal() -> None:
    g4 = _StubModelInfo("gemini-4-hydrogen")
    interaction = inter.Interaction.model_validate(
        {
            "status": "completed",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "code_execution_call",
                    "id": "ce_compact",
                    "arguments": {"code": "print('secret')", "language": "python"},
                },
                {
                    "type": "code_execution_result",
                    "call_id": "ce_compact",
                    "result": "SECRET_LARGE_PAYLOAD_12345",
                    "is_error": False,
                },
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Done."}],
                },
            ],
        }
    )
    out = interactions_model_output(interaction, "gemini-4-hydrogen")
    assert isinstance(out.message.content, list)
    orig_tool_use = next(
        c for c in out.message.content if isinstance(c, ContentToolUse)
    )
    assert isinstance(orig_tool_use.internal, dict)

    # Simulate CompactionEdit clearing ContentToolUse.result while keeping internal
    cleared_tool_use = orig_tool_use.model_copy(update={"result": TOOL_RESULT_REMOVED})
    compacted_msg = out.message.model_copy(
        update={
            "content": [
                cleared_tool_use if isinstance(c, ContentToolUse) else c
                for c in out.message.content
            ]
        }
    )

    replayed, _ = interactions_input_steps(
        [ChatMessageUser(content="run"), compacted_msg], g4
    )
    res_steps = [s for s in replayed if s["type"] == "code_execution_result"]
    assert len(res_steps) == 1
    assert res_steps[0]["result"] == TOOL_RESULT_REMOVED
    assert "SECRET_LARGE_PAYLOAD_12345" not in json.dumps(replayed)
    inter.CodeExecutionResultStep.model_validate(res_steps[0])

    # Original part.internal was never mutated
    assert isinstance(cleared_tool_use.internal, dict)
    stored = cleared_tool_use.internal[INTERACTIONS_STEPS_KEY]
    assert isinstance(stored, list)
    assert isinstance(stored[1], dict)
    assert stored[1]["result"] == "SECRET_LARGE_PAYLOAD_12345"


@pytest.mark.parametrize("shared_id", ["", "dup_gs_1"])
def test_server_tool_duplicate_and_empty_call_id_pairing_and_replay_order(
    shared_id: str,
) -> None:
    g4 = _StubModelInfo("gemini-4-hydrogen")
    interaction = inter.Interaction.model_validate(
        {
            "status": "completed",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "google_search_call",
                    "id": shared_id,
                    "arguments": {"queries": ["first"]},
                },
                {
                    "type": "google_search_result",
                    "call_id": shared_id,
                    "result": [{"search_suggestions": "res1"}],
                },
                {
                    "type": "google_search_call",
                    "id": shared_id,
                    "arguments": {"queries": ["second"]},
                },
                {
                    "type": "google_search_result",
                    "call_id": shared_id,
                    "result": [{"search_suggestions": "res2"}],
                },
            ],
        }
    )
    out = interactions_model_output(interaction, "gemini-4-hydrogen")
    assert isinstance(out.message.content, list)
    tool_uses = [c for c in out.message.content if isinstance(c, ContentToolUse)]
    assert len(tool_uses) == 2
    assert "res1" in tool_uses[0].result
    assert "res2" not in tool_uses[0].result
    assert "res2" in tool_uses[1].result
    assert "res1" not in tool_uses[1].result

    replayed, _ = interactions_input_steps(
        [ChatMessageUser(content="q"), out.message], g4
    )
    assert [s["type"] for s in replayed[1:]] == [
        "google_search_call",
        "google_search_result",
        "google_search_call",
        "google_search_result",
    ]


def test_defensive_edge_cases_empty_summary_processing_tuples_safety_obj_negative_usage() -> (
    None
):
    g4 = _StubModelInfo("gemini-4-hydrogen")

    # 1. Empty summary="" preserves visible reasoning when redacted=False
    msg_reasoning = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="Visible thought text",
                summary="",
                redacted=False,
            ),
            ContentText(text="Answer"),
        ]
    )
    steps_reasoning, _ = interactions_input_steps([msg_reasoning], g4)
    assert [s["type"] for s in steps_reasoning] == ["thought", "model_output"]
    assert steps_reasoning[0]["summary"] == [
        {"type": "text", "text": "Visible thought text"}
    ]

    # 2. VideoContent.processing omits empty/whitespace strings & normalizes {"type": "agentic"} -> "agentic"
    msg_video = ChatMessageUser(
        content=[
            ContentVideo(
                video="gs://bucket/a.mp4",
                format="mp4",
                internal={"processing": ""},
            ),
            ContentVideo(
                video="gs://bucket/b.mp4",
                format="mp4",
                internal={"processing": "   "},
            ),
            ContentVideo(
                video="gs://bucket/c.mp4",
                format="mp4",
                internal={"processing": {"type": "AGENTIC"}},
            ),
        ]
    )
    steps_video, _ = interactions_input_steps([msg_video], g4)
    vid_items = steps_video[0]["content"]
    assert "processing" not in vid_items[0]
    assert "processing" not in vid_items[1]
    assert vid_items[2]["processing"] == "agentic"
    validated_vid_step = inter.UserInputStep.model_validate(steps_video[0])
    assert validated_vid_step.content is not None
    assert len(validated_vid_step.content) == 3

    # 3. sanitize_vertex_struct_value handles empty tuples () inside dicts on Vertex
    sanitized_tuple = sanitize_vertex_struct_value({"a": ()}, is_vertex=True)
    assert isinstance(sanitized_tuple, str)
    assert json.loads(sanitized_tuple) == {"a": []}
    assert sanitize_vertex_struct_value({"a": ()}, is_vertex=False) == {"a": ()}

    # 4. interactions_safety_settings supports SDK SafetySetting Pydantic objects
    sdk_settings = [
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            threshold=HarmBlockThreshold.BLOCK_LOW_AND_ABOVE,
            method=HarmBlockMethod.SEVERITY,
        ),
        SafetySetting(
            category=HarmCategory.HARM_CATEGORY_UNSPECIFIED,
            threshold=HarmBlockThreshold.BLOCK_NONE,
        ),
    ]
    wire_safety = interactions_safety_settings(sdk_settings)
    assert wire_safety == [
        {
            "type": "hate_speech",
            "threshold": "block_low_and_above",
            "method": "severity",
        }
    ]
    inter.SafetySetting.model_validate(wire_safety[0])

    # 5. Negative usage counts clamped to 0
    neg_usage = interactions_usage_to_model_usage(
        {
            "total_input_tokens": -5,
            "total_cached_tokens": -2,
            "total_tool_use_tokens": -1,
            "total_output_tokens": -3,
            "total_thought_tokens": -4,
            "total_tokens": -10,
        }
    )
    assert neg_usage == ModelUsage(
        input_tokens=0,
        output_tokens=0,
        total_tokens=0,
        input_tokens_cache_read=None,
        reasoning_tokens=0,
    )
