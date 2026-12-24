"""Offline unit tests for Gemini Interactions API protocol conversion."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Literal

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

import inspect_ai._util.logger as _logger_mod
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
from inspect_ai.model._providers._google_interactions_chain import (
    build_chain_scope,
    compute_messages_chain_hash,
    resolve_stateful_chain,
    resolve_store_mode,
    stamp_stored_interaction_message,
)
from inspect_ai.model._providers._google_interactions_common import (
    DEFAULT_INTERACTIONS_SAFETY_SETTINGS,
    INTERACTIONS_CHAIN_STATE_KEY,
    INTERACTIONS_RESPONSE_ID_KEY,
    INTERACTIONS_STEPS_KEY,
    INTERACTIONS_THOUGHT_KEY,
    RAW_TOOL_ARGUMENTS_KEY,
    interactions_model_call_filter,
    is_google_model_name,
    is_interactions_blocked_error,
    is_interactions_context_overflow,
    serialize_interactions_obj,
)
from inspect_ai.model._providers._google_interactions_input import (
    _apply_safety_acknowledgement,
    interactions_generation_config,
    interactions_input_steps,
    interactions_safety_settings,
    interactions_tool_choice,
    interactions_tools,
)
from inspect_ai.model._providers._google_interactions_output import (
    interactions_chat_choices,
    interactions_citations_from_annotations,
    interactions_model_output,
    interactions_status_to_stop_reason,
    interactions_stop_details,
    interactions_usage_to_model_usage,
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
from inspect_ai.tool._mcp._remote import (
    mcp_server_tool,
    redact_interactions_mcp_tools,
)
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
def _clear_warn_once_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure warn_once emits deterministically in every test."""
    monkeypatch.setattr(_logger_mod, "_warned", [])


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


def test_resolve_store_mode_honors_caller_intent_without_backend_downgrade() -> None:
    # Default model stateless mode
    default_mode = resolve_store_mode(
        interactions_store=None,
        background=None,
        previous_interaction_id=None,
    )
    assert default_mode.store is False
    assert default_mode.background is False
    assert default_mode.previous_interaction_id is None

    # background=True enables store uniformly across Gemini API and Vertex AI
    bg_mode = resolve_store_mode(
        interactions_store=None,
        background=True,
        previous_interaction_id=None,
    )
    assert bg_mode.store is True
    assert bg_mode.background is True

    # Explicit interactions_store=True is never downgraded on mixed assistant turns
    explicit_store = resolve_store_mode(
        interactions_store=True,
        background=None,
        previous_interaction_id=None,
    )
    assert explicit_store.store is True
    assert explicit_store.background is False

    # Chaining with previous_interaction_id enables store=True
    chained = resolve_store_mode(
        interactions_store=True,
        background=None,
        previous_interaction_id="v1_prev",
    )
    assert chained.store is True
    assert chained.background is False
    assert chained.previous_interaction_id == "v1_prev"

    # Agent interactions omit store when unset so server defaults apply
    agent_default = resolve_store_mode(
        interactions_store=None,
        background=None,
        previous_interaction_id=None,
        is_agent=True,
    )
    assert agent_default.store is None
    assert agent_default.background is False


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


def test_unsigned_function_call_unpatched_and_foreign_reasoning_stripping() -> None:
    gemini4 = _StubModelInfo("gemini-4-hydrogen")
    gemini25 = _StubModelInfo("gemini-2.5-pro")

    # Unsigned client function calls replay untouched (never inject synthetic thought)
    unsigned_msg = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(id="c1", function="f1", arguments={"x": 1}),
            ToolCall(id="c2", function="f2", arguments={"x": 2}),
        ],
    )
    steps_g4, _ = interactions_input_steps([unsigned_msg], gemini4)
    assert [s["type"] for s in steps_g4] == ["function_call", "function_call"]
    assert "skip_thought_signature_validator" not in json.dumps(steps_g4)

    steps_g25, _ = interactions_input_steps([unsigned_msg], gemini25)
    assert [s["type"] for s in steps_g25] == ["function_call", "function_call"]

    # Foreign-provider reasoning stripped (Anthropic, OpenAI rs_*, arbitrary unknown vendor)
    for foreign_model in (
        "anthropic/claude-sonnet-4-5",
        "custom-vendor/future-model-9",
    ):
        foreign_msg = ChatMessageAssistant(
            model=foreign_model,
            content=[
                ContentReasoning(
                    reasoning="Foreign thinking",
                    signature="foreign_opaque_sig",
                    redacted=False,
                ),
                ContentText(text="Final answer"),
            ],
        )
        steps_foreign, _ = interactions_input_steps([foreign_msg], gemini4)
        assert [s["type"] for s in steps_foreign] == ["model_output"]
        assert "foreign_opaque_sig" not in json.dumps(steps_foreign)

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
    assert [s["type"] for s in steps_oai] == ["function_call"]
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
        ("gemini-helium", "xhigh", "xhigh", False),
        ("gemini-helium", "minimal", "minimal", False),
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


def test_xhigh_lowered_warns_once_per_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lowering xhigh/max to high warns once per model, matching GenerateContent (#7574)."""
    efforts: tuple[Literal["xhigh", "max"], ...] = ("xhigh", "max")
    with caplog.at_level(logging.WARNING):
        for model_name in (
            "gemini-4-carbon",
            "gemini-3-flash-preview",
            "gemini-4-carbon",
        ):
            for effort in efforts:
                gen_cfg, _ = interactions_generation_config(
                    GenerateConfig(reasoning_effort=effort),
                    tools=[],
                    tool_choice="auto",
                    model_info=_StubModelInfo(model_name),
                )
                assert gen_cfg["thinking_level"] == "high"
        for model_name in ("gemini-4-hydrogen", "gemini-helium"):
            for effort in efforts:
                gen_cfg, _ = interactions_generation_config(
                    GenerateConfig(reasoning_effort=effort),
                    tools=[],
                    tool_choice="auto",
                    model_info=_StubModelInfo(model_name),
                )
                assert gen_cfg["thinking_level"] == "xhigh"
    assert [r.getMessage() for r in caplog.records] == [
        "Inspect maps xhigh and max to high for model gemini-4-carbon.",
        "Inspect maps xhigh and max to high for model gemini-3-flash-preview.",
    ]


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
# Group 4: Multimodal Inputs & Tool Results
# ===========================================================================


def test_multimodal_all_five_types_and_video_normalizations() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    msg = ChatMessageUser(
        content=[
            ContentText(text="Analyze all media"),
            ContentImage(image=_TINY_PNG_URI, detail="original"),
            ContentImage(image=_TINY_PNG_URI, detail="low"),
            ContentAudio(audio=_TINY_WAV_URI, format="wav"),
            ContentVideo(
                video=_TINY_MOV_URI,
                format="mov",
                internal={"processing": "AGENTIC", "resolution": "HIGH"},
            ),
            ContentVideo(
                video=_TINY_MP4_URI,
                format="mp4",
                internal={"processing": {"type": "STATIC", "fps": 1.5}},
            ),
            ContentDocument(document=_TINY_PDF_URI, mime_type="application/pdf"),
        ]
    )
    steps, _ = interactions_input_steps([msg], model_info)
    assert len(steps) == 1
    content = steps[0]["content"]
    assert len(content) == 7

    assert content[0] == {"type": "text", "text": "Analyze all media"}
    assert content[1] == {
        "type": "image",
        "data": _TINY_PNG_B64,
        "mime_type": "image/png",
        "resolution": "ultra_high",
    }
    assert content[2] == {
        "type": "image",
        "data": _TINY_PNG_B64,
        "mime_type": "image/png",
        "resolution": "low",
    }
    assert content[3] == {
        "type": "audio",
        "data": _TINY_WAV_B64,
        "mime_type": "audio/wav",
    }
    assert content[4] == {
        "type": "video",
        "data": _TINY_MP4_B64,
        "mime_type": "video/mov",
        "resolution": "high",
        "processing": "agentic",
    }
    assert content[5] == {
        "type": "video",
        "data": _TINY_MP4_B64,
        "mime_type": "video/mp4",
        "processing": {"type": "static", "fps": 1.5},
    }
    assert content[6] == {
        "type": "document",
        "data": _TINY_PDF_B64,
        "mime_type": "application/pdf",
    }

    validated = inter.UserInputStep.model_validate(steps[0])
    assert validated.content is not None
    assert len(validated.content) == 7
    vid4 = validated.content[4]
    assert isinstance(vid4, inter.VideoContent)
    assert vid4.mime_type == "video/mov"
    assert vid4.processing == "agentic"
    assert type(vid4.processing) is str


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

    # All 4 function_result steps keep multimodal subcontent inline with per-call attribution
    assert [s["type"] for s in steps] == [
        "function_result",
        "function_result",
        "function_result",
        "function_result",
    ]
    assert steps[0]["result"] == [
        {"type": "text", "text": "Rendered successfully."},
        {"type": "image", "data": _TINY_PNG_B64, "mime_type": "image/png"},
    ]
    assert steps[0]["is_error"] is False
    assert [item["type"] for item in steps[1]["result"]] == ["text", "document"]
    assert steps[1]["result"][1]["mime_type"] == "application/pdf"
    assert [item["type"] for item in steps[2]["result"]] == ["text", "audio"]
    assert steps[2]["result"][1]["mime_type"] == "audio/wav"
    assert steps[3]["is_error"] is True
    assert steps[3]["result"] == "Permission denied"

    # Error tool results carrying screenshots also keep inline media
    err_img_steps, _ = interactions_input_steps(
        [
            ChatMessageTool(
                tool_call_id="c5",
                function="browser_step",
                content=[ContentImage(image=_TINY_PNG_URI)],
                error=ToolCallError("unknown", "Element missing"),
            )
        ],
        model_info,
    )
    assert err_img_steps[0]["is_error"] is True
    assert [i["type"] for i in err_img_steps[0]["result"]] == ["text", "image"]

    # Every emitted step validates cleanly with SDK models
    for step in [*steps, *err_img_steps]:
        inter.FunctionResultStep.model_validate(step)


def test_tool_results_identical_across_gemini_and_vertex() -> None:
    gemini_info = _StubModelInfo("gemini-4-hydrogen", vertex=False)
    vertex_info = _StubModelInfo("gemini-4-hydrogen", vertex=True)
    msg = ChatMessageTool(
        tool_call_id="c1",
        function="search",
        content=json.dumps({"items": [], "nested": {"tags": []}}),
    )
    assert interactions_input_steps([msg], gemini_info) == interactions_input_steps(
        [msg], vertex_info
    )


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
    base_cu = _tool_to_info(computer())
    # Match google.py: native computer_use activates on computer-use models or explicit option
    assert (
        interactions_tools([base_cu], _StubModelInfo("gemini-3-flash-preview"))[0][
            "type"
        ]
        == "computer_use"
    )
    assert interactions_tools([base_cu], model_info)[0]["type"] == "function"
    cu_tool = base_cu.model_copy(
        update={"options": {**(base_cu.options or {}), "computer_use": {}}}
    )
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


def test_tool_choice_mapping_and_mixed_tools_validated() -> None:
    fn_only = [{"type": "function", "name": "foo"}]
    native_only = [{"type": "google_search"}]
    mixed_search = [{"type": "function", "name": "foo"}, {"type": "google_search"}]
    mixed_code = [{"type": "function", "name": "foo"}, {"type": "code_execution"}]
    mixed_mcp = [{"type": "function", "name": "foo"}, {"type": "mcp_server"}]
    mixed_url = [{"type": "function", "name": "foo"}, {"type": "url_context"}]
    mixed_cu = [{"type": "function", "name": "foo"}, {"type": "computer_use"}]

    assert interactions_tool_choice("auto", []) is None
    assert interactions_tool_choice("auto", fn_only) == "auto"
    assert interactions_tool_choice("auto", native_only) is None
    assert interactions_tool_choice("auto", mixed_search) == "validated"
    assert interactions_tool_choice("auto", mixed_code) == "validated"
    assert interactions_tool_choice("auto", mixed_mcp) == "auto"
    assert interactions_tool_choice("auto", mixed_url) == "auto"
    assert interactions_tool_choice("auto", mixed_cu) == "auto"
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
        "thinking_summaries": "auto",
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

    # Combined text JSON schema + image output modality (with options) -> list[ResponseFormat]
    _, combined_fmt = interactions_generation_config(
        GenerateConfig(
            response_schema=schema,
            modalities=[
                ImageOutput.model_construct(
                    options={
                        "google": {
                            "aspect_ratio": "16:9",
                            "image_size": "2K",
                        }
                    }
                )
            ],
        ),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert isinstance(combined_fmt, list)
    assert [f["type"] for f in combined_fmt] == ["text", "image"]
    assert combined_fmt[1] == {
        "type": "image",
        "aspect_ratio": "16:9",
        "image_size": "2K",
    }
    inter.ImageResponseFormat.model_validate(combined_fmt[1])

    # Plain ImageOutput includes both text and image modalities (matching google.py)
    _, img_only_fmt = interactions_generation_config(
        GenerateConfig(modalities=[ImageOutput()]),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert img_only_fmt == [{"type": "text"}, {"type": "image"}]

    # Sampling ranges pass through untouched for server validation; absent params warn once
    with caplog.at_level(logging.WARNING):
        guarded_cfg, _ = interactions_generation_config(
            GenerateConfig(
                temperature=2.5,
                top_p=1.5,
                top_k=40,
                frequency_penalty=0.5,
                presence_penalty=0.5,
                logit_bias={10: 1.0},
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
    assert guarded_cfg == {
        "thinking_summaries": "auto",
        "temperature": 2.5,
        "top_p": 1.5,
    }
    warn_text = "\n".join(r.message for r in caplog.records)
    for token in (
        "top_k",
        "frequency_penalty",
        "presence_penalty",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "num_choices",
    ):
        assert token in warn_text
    # Sampling values, cache_prompt, and cached_content are never stripped/warned here
    for not_warned in ("temperature", "top_p", "cache_prompt", "cached_content"):
        assert not_warned not in warn_text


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

    # Caller-specified categories, thresholds, and future values pass verbatim (no backend rewrite)
    verbatim_wire = interactions_safety_settings(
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
                "threshold": HarmBlockThreshold.BLOCK_NONE,
            },
            {
                "category": HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                "threshold": HarmBlockThreshold.BLOCK_ONLY_HIGH,
            },
            {"type": "jailbreak", "threshold": "block_none"},
            {"type": "image_hate", "threshold": "block_low_and_above"},
            {
                "type": "future_category",
                "threshold": "future_threshold",
                "method": "future_method",
            },
        ]
    )
    assert verbatim_wire == [
        {"type": "civic_integrity", "threshold": "block_none"},
        {"type": "harassment", "threshold": "block_none"},
        {"type": "hate_speech", "threshold": "block_only_high"},
        {"type": "jailbreak", "threshold": "block_none"},
        {"type": "image_hate", "threshold": "block_low_and_above"},
        {
            "type": "future_category",
            "threshold": "future_threshold",
            "method": "future_method",
        },
    ]
    # Note: latest duplicate entry moves to end with deduplicated type.
    assert len({e["type"] for e in verbatim_wire}) == len(verbatim_wire)
    assert len(DEFAULT_INTERACTIONS_SAFETY_SETTINGS) == 4
    assert all(s["threshold"] == "off" for s in DEFAULT_INTERACTIONS_SAFETY_SETTINGS)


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
# Group 9: Usage Conversion & input_context_tokens
# ===========================================================================


@pytest.mark.parametrize(
    ("raw_usage", "expected"),
    [
        # Gemini API Hydrogen Turn 1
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
        # Vertex AI Hydrogen warm cache hit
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
    # content_filter outputs keep ModelOutput.error unset (explanation lives in stop_details)
    assert out_safety.error is None
    assert out_safety.choices[0].stop_details is not None
    assert out_safety.choices[0].stop_details.type == "safety"
    assert out_safety.choices[0].stop_details.category == "safety"
    assert out_safety.choices[0].stop_details.explanation == "Blocked by safety policy"

    ctx_interaction = inter.Interaction.model_validate(
        {
            "status": "failed",
            "steps": [
                {
                    "type": "model_output",
                    "error": {
                        "code": 3,
                        "message": "The input token count exceeds the maximum number of tokens allowed.",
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
    assert (
        details.explanation
        == "The input token count exceeds the maximum number of tokens allowed."
    )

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
        is_stored=True,
    )

    assert output.response_id == "v1_abc123"
    assert output.message.metadata == {INTERACTIONS_RESPONSE_ID_KEY: "v1_abc123"}
    assert output.metadata is not None
    assert output.metadata["interaction_id"] == "v1_abc123"
    assert output.metadata["status"] == "completed"
    # When the server omits previous_interaction_id, do not fabricate one client-side
    assert "previous_interaction_id" not in output.metadata
    # Unstored responses never stamp INTERACTIONS_RESPONSE_ID_KEY on the assistant message
    unstored_out = interactions_model_output(full, "gemini-4-hydrogen", is_stored=False)
    assert unstored_out.message.metadata is None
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
    #    sampling parameters pass through verbatim without client-side clamping.
    with caplog.at_level(logging.WARNING):
        cfg_none, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort="none", temperature=-0.1, top_p=-0.2),
            tools=[],
            tool_choice="auto",
            model_info=model_info,
        )
    assert cfg_none == {
        "thinking_summaries": "auto",
        "temperature": -0.1,
        "top_p": -0.2,
    }
    warn_text = "\n".join(r.message for r in caplog.records)
    assert "cannot be disabled" in warn_text

    cfg_bounds_lo, _ = interactions_generation_config(
        GenerateConfig(temperature=0.0, top_p=0.0),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert cfg_bounds_lo == {
        "thinking_summaries": "auto",
        "temperature": 0.0,
        "top_p": 0.0,
    }

    cfg_bounds_hi, _ = interactions_generation_config(
        GenerateConfig(temperature=2.0, top_p=1.0),
        tools=[],
        tool_choice="auto",
        model_info=model_info,
    )
    assert cfg_bounds_hi == {
        "thinking_summaries": "auto",
        "temperature": 2.0,
        "top_p": 1.0,
    }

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
# Group 11: Edge-Case & Conversion Regressions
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
    chain_foreign = resolve_stateful_chain(foreign_msgs)
    assert chain_foreign.previous_interaction_id is None
    assert chain_foreign.resumed_from_index is None
    assert len(chain_foreign.messages) == 3

    # Unprefixed metadata["interaction_id"] is never auto-chained (even on Gemini).
    for model_tag in ("anthropic/claude-sonnet-4-5", "gemini-4-hydrogen"):
        unprefixed_msgs: list[ChatMessage] = [
            ChatMessageUser(content="Turn 1"),
            ChatMessageAssistant(
                content="Reply",
                model=model_tag,
                metadata={"interaction_id": "int_unprefixed_1"},
            ),
            ChatMessageUser(content="Turn 2"),
        ]
        assert resolve_stateful_chain(unprefixed_msgs).previous_interaction_id is None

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
    assert resolve_stateful_chain(generic_resp_msgs).previous_interaction_id is None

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

    # 2b. Dict tool results preserve nested empty lists when acknowledged.
    dict_step: dict[str, Any] = {
        "type": "function_result",
        "call_id": "sd_dict",
        "name": "custom_fn",
        "result": {"status": "ok"},
        "is_error": False,
    }
    _apply_safety_acknowledgement(dict_step)
    assert dict_step["result"] == {"status": "ok", "safety_acknowledgement": "true"}
    inter.FunctionResultStep.model_validate(dict_step)

    empty_list_step: dict[str, Any] = {
        "type": "function_result",
        "call_id": "sd_vdict",
        "name": "custom_fn",
        "result": {"items": []},
        "is_error": False,
    }
    _apply_safety_acknowledgement(empty_list_step)
    assert empty_list_step["result"] == {"items": [], "safety_acknowledgement": "true"}


def test_safety_decision_no_cross_turn_leakage() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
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
    # Gemini 2.5 forwards thinking_level and thinking_summaries natively
    g25_pro = _StubModelInfo("gemini-2.5-pro")
    cfg_25, _ = interactions_generation_config(
        GenerateConfig(reasoning_effort="high"),
        tools=[],
        tool_choice="auto",
        model_info=g25_pro,
    )
    assert cfg_25 == {"thinking_level": "high", "thinking_summaries": "auto"}

    g25_flash = _StubModelInfo("gemini-2.5-flash")
    cfg_25_flash, _ = interactions_generation_config(
        GenerateConfig(reasoning_effort="minimal"),
        tools=[],
        tool_choice="auto",
        model_info=g25_flash,
    )
    assert cfg_25_flash == {"thinking_level": "minimal", "thinking_summaries": "auto"}

    # Flash reasoning_effort="none" warns once (no thinking_budget=0 on Interactions) and disables summaries
    with caplog.at_level(logging.WARNING):
        cfg_25_none, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort="none"),
            tools=[],
            tool_choice="auto",
            model_info=g25_flash,
        )
    assert cfg_25_none == {"thinking_summaries": "none"}
    assert any("disabling thinking" in r.message for r in caplog.records)

    # Non-thinking Gemini 2.0 omits BOTH thinking_level and thinking_summaries (only warns when set)
    caplog.clear()
    g20 = _StubModelInfo("gemini-2.0-flash")
    cfg_20_default, _ = interactions_generation_config(
        GenerateConfig(),
        tools=[],
        tool_choice="auto",
        model_info=g20,
    )
    assert cfg_20_default == {}
    with caplog.at_level(logging.WARNING):
        cfg_20, _ = interactions_generation_config(
            GenerateConfig(reasoning_effort="low", reasoning_summary="detailed"),
            tools=[],
            tool_choice="auto",
            model_info=g20,
        )
    assert cfg_20 == {}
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
                video=_TINY_MP4_URI,
                format="mp4",
                internal={"processing": ""},
            ),
            ContentVideo(
                video=_TINY_MP4_URI,
                format="mp4",
                internal={"processing": "   "},
            ),
            ContentVideo(
                video=_TINY_MP4_URI,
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

    # 3. Empty/partial usage behavior: empty returns None; missing total_tokens computes sum
    assert interactions_usage_to_model_usage({}) is None
    partial_usage = interactions_usage_to_model_usage(
        {"total_input_tokens": 10, "total_output_tokens": 4, "total_thought_tokens": 3}
    )
    assert partial_usage == ModelUsage(
        input_tokens=10,
        output_tokens=7,
        total_tokens=17,
        input_tokens_cache_read=None,
        reasoning_tokens=3,
    )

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


# ===========================================================================
# Group 12: Parity & Audit Regression Coverage
# ===========================================================================


def test_zero_arg_function_omits_parameters_for_gc_token_parity() -> None:
    model_info = _StubModelInfo("gemini-4-hydrogen")
    zero_arg = ToolInfo(
        name="list_workspace_files",
        description="List files.",
        parameters=ToolParams(),
    )
    wire = interactions_tools([zero_arg], model_info)
    assert wire == [
        {
            "type": "function",
            "name": "list_workspace_files",
            "description": "List files.",
        }
    ]
    inter.Function.model_validate(wire[0])


def test_compaction_edit_preserves_list_result_schemas_and_call_order() -> None:
    from inspect_ai.model._compaction.edit import _clear_reasoning

    g4 = _StubModelInfo("gemini-4-hydrogen")
    # 1. All list-typed server-tool results clear to [] and validate cleanly in SDK
    interaction = inter.Interaction.model_validate(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "thought",
                    "signature": "sig_1",
                    "summary": [{"type": "text", "text": "Search first."}],
                },
                {
                    "type": "google_search_call",
                    "id": "gs1",
                    "arguments": {"queries": ["inspect ai"]},
                },
                {
                    "type": "google_search_result",
                    "call_id": "gs1",
                    "result": [{"search_suggestions": "Inspect AI"}],
                },
                {
                    "type": "url_context_call",
                    "id": "uc1",
                    "arguments": {"urls": ["https://inspect.aisi.org.uk"]},
                },
                {
                    "type": "url_context_result",
                    "call_id": "uc1",
                    "result": [
                        {"url": "https://inspect.aisi.org.uk", "status": "success"}
                    ],
                },
                {
                    "type": "google_maps_call",
                    "id": "gm1",
                    "arguments": {"queries": ["SF"]},
                },
                {
                    "type": "google_maps_result",
                    "call_id": "gm1",
                    "result": [{"places": [{"name": "SF", "place_id": "p1"}]}],
                },
                {
                    "type": "thought",
                    "signature": "sig_2",
                    "summary": [{"type": "text", "text": "Now call f1."}],
                },
                {
                    "type": "function_call",
                    "id": "fc_first",
                    "name": "f1",
                    "arguments": {"a": 1},
                },
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "Interim note."}],
                },
                {
                    "type": "thought",
                    "signature": "sig_3",
                    "summary": [{"type": "text", "text": "Now call f2."}],
                },
                {
                    "type": "function_call",
                    "id": "fc_second",
                    "name": "f2",
                    "arguments": {"b": 2},
                },
            ],
        }
    )
    out = interactions_model_output(interaction, "gemini-4-hydrogen")

    # Clear every server tool result AND clear all visible thinking via CompactionEdit helper
    assert isinstance(out.message.content, list)
    cleared_content = [
        c.model_copy(update={"result": TOOL_RESULT_REMOVED})
        if isinstance(c, ContentToolUse)
        else c
        for c in out.message.content
    ]
    compacted = _clear_reasoning(
        out.message.model_copy(update={"content": cleared_content})
    )

    replayed, _ = interactions_input_steps(
        [ChatMessageUser(content="go"), compacted], g4
    )
    # Validate cleared list-typed server tool results against SDK Pydantic models
    gs_res = next(s for s in replayed if s["type"] == "google_search_result")
    uc_res = next(s for s in replayed if s["type"] == "url_context_result")
    gm_res = next(s for s in replayed if s["type"] == "google_maps_result")
    assert gs_res["result"] == []
    assert uc_res["result"] == []
    assert gm_res["result"] == []
    inter.GoogleSearchResultStep.model_validate(gs_res)
    inter.URLContextResultStep.model_validate(uc_res)
    inter.GoogleMapsResultStep.model_validate(gm_res)

    # Interleaved call order AND call-specific thought signatures survive thinking removal
    tail_types = [s["type"] for s in replayed[7:]]
    assert tail_types == [
        "thought",
        "function_call",
        "model_output",
        "thought",
        "function_call",
    ]
    assert replayed[7] == {"type": "thought", "signature": "sig_2"}
    assert replayed[8]["id"] == "fc_first"
    assert replayed[10] == {"type": "thought", "signature": "sig_3"}
    assert replayed[11]["id"] == "fc_second"


def test_stateful_chain_invalidates_on_edit_compaction_and_scope_change() -> None:
    u1 = ChatMessageUser(content="Secret value is 123")
    a1 = ChatMessageAssistant(content="Noted.", model="gemini-4-hydrogen")
    scope_a = "gemini|gemini-4-hydrogen|||https://generativelanguage.googleapis.com/"
    scope_b = "vertex|gemini-4-hydrogen|proj|global|https://aiplatform.googleapis.com/"
    stamp_stored_interaction_message(
        a1, interaction_id="int_stored_1", prior_messages=[u1], chain_scope=scope_a
    )
    assert isinstance(a1.metadata, dict)
    assert INTERACTIONS_CHAIN_STATE_KEY in a1.metadata

    # Unmodified prefix + same scope chains cleanly
    ok = resolve_stateful_chain(
        [
            ChatMessageUser(content="Secret value is 123"),
            a1,
            ChatMessageUser(content="Next"),
        ],
        chain_scope=scope_a,
    )
    assert ok.previous_interaction_id == "int_stored_1"
    assert ok.resumed_from_index == 1

    # Edited prior message invalidates chain -> full history replay
    edited = resolve_stateful_chain(
        [ChatMessageUser(content="REDACTED"), a1, ChatMessageUser(content="Next")],
        chain_scope=scope_a,
    )
    assert edited.previous_interaction_id is None
    assert len(edited.messages) == 3

    # Inserted message invalidates chain -> full history replay
    inserted = resolve_stateful_chain(
        [
            ChatMessageUser(content="Injected"),
            ChatMessageUser(content="Secret value is 123"),
            a1,
            ChatMessageUser(content="Next"),
        ],
        chain_scope=scope_a,
    )
    assert inserted.previous_interaction_id is None

    # Cross-backend or cross-model switch invalidates chain -> full history replay
    switched = resolve_stateful_chain(
        [u1, a1, ChatMessageUser(content="Next")],
        chain_scope=scope_b,
    )
    assert switched.previous_interaction_id is None

    # Safety decision on sliced-out assistant turn still acknowledges the trailing tool result
    raw_sd = {
        "id": "int_sd_1",
        "status": "requires_action",
        "model": "gemini-4-hydrogen",
        "steps": [
            {
                "type": "function_call",
                "id": "call_sd",
                "name": "risky_op",
                "arguments": {
                    "target": "db",
                    "safety_decision": {"decision": "require_confirmation"},
                },
            }
        ],
    }
    sd_out = interactions_model_output(
        raw_sd,
        "gemini-4-hydrogen",
        is_stored=True,
        prior_messages=[u1],
        chain_scope=scope_a,
    )
    tool_reply = ChatMessageTool(
        tool_call_id="call_sd",
        function="risky_op",
        content=[
            ContentText(text="executed"),
            ContentImage(image=_TINY_PNG_URI),
        ],
    )
    sliced_sd, _ = interactions_input_steps(
        [u1, sd_out.message, tool_reply],
        _StubModelInfo("gemini-4-hydrogen"),
        previous_interaction_id="int_sd_1",
        resumed_from_index=1,
    )
    assert len(sliced_sd) == 1
    assert sliced_sd[0]["type"] == "function_result"
    # Merged into the single text item (no extra dangling text element)
    assert len(sliced_sd[0]["result"]) == 2
    assert json.loads(sliced_sd[0]["result"][0]["text"]) == {
        "output": "executed",
        "safety_acknowledgement": "true",
    }
    assert sliced_sd[0]["result"][1]["type"] == "image"


def test_exact_error_classification_no_false_positive_400s() -> None:
    # Real blocked codes map to content_filter
    for blocked in (
        "safety",
        "recitation",
        "prohibited_content",
        "content_blocked",
        "jailbreak",
        "model_armor",
        "image_other",
        "escalation",
        "spii",
        "blocklist",
    ):
        assert is_interactions_blocked_error(blocked, "blocked")
    # Vertex prompt-block message with invalid_request maps to content_filter
    assert is_interactions_blocked_error(
        "invalid_request", "The prompt is blocked due to safety settings."
    )
    # Parameter/schema 400s containing words like 'safety', 'prohibited', 'refusal' never match!
    for false_msg in (
        "Unknown parameter 'disabled_safety_policies'.",
        "response_format is prohibited when function tools are set.",
        "Schema property 'refusal' has unsupported keyword.",
        "Invalid value for safety threshold 'block_none'.",
    ):
        assert not is_interactions_blocked_error("invalid_request", false_msg)

    # max_output_tokens / schema range 400s never match context overflow
    for non_overflow in (
        "max_output_tokens exceeds the maximum value 65536.",
        "stop_sequences length is too_long (max 5).",
        "Parameter token_limit is unknown.",
    ):
        assert not is_interactions_context_overflow("invalid_request", non_overflow)
    assert is_interactions_context_overflow(
        "invalid_request",
        "The input token count exceeds the maximum number of tokens allowed (1048576).",
    )
    assert is_interactions_context_overflow("context_length_exceeded", "too large")

    # agent_max_token_limit maps to max_tokens
    assert (
        interactions_status_to_stop_reason(
            "failed", errors=[{"code": "agent_max_token_limit", "message": "Hit cap"}]
        )
        == "max_tokens"
    )


def test_empty_call_ids_malformed_args_continued_text_and_filter_precision() -> None:
    # 1. Parallel empty call IDs receive distinct fallback IDs; malformed args set parse_error
    out = interactions_model_output(
        {
            "status": "requires_action",
            "steps": [
                {"type": "function_call", "id": "", "name": "ping", "arguments": {}},
                {"type": "function_call", "id": "", "name": "ping", "arguments": {}},
                {
                    "type": "function_call",
                    "id": "bad_1",
                    "name": "calc",
                    RAW_TOOL_ARGUMENTS_KEY: '{"x": invalid',
                },
            ],
        },
        "gemini-4-hydrogen",
    )
    assert out.message.tool_calls is not None
    assert len(out.message.tool_calls) == 3
    assert out.message.tool_calls[0].id.startswith("ping_")
    assert out.message.tool_calls[1].id.startswith("ping_")
    assert out.message.tool_calls[0].id != out.message.tool_calls[1].id
    assert out.message.tool_calls[2].parse_error is not None
    assert out.message.tool_calls[2].arguments == {}

    # 2. Multi-hop continuation joins split JSON without injecting newlines & shifts citations
    cont_out = interactions_model_output(
        {
            "status": "completed",
            "continuation_ids": ["hop_1", "hop_2"],
            "steps": [
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": '{"key": "hel'}],
                },
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "text",
                            "text": 'lo"}',
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "start_index": 0,
                                    "end_index": 2,
                                    "url": "https://example.com",
                                }
                            ],
                        }
                    ],
                },
            ],
            "usage": {
                "total_input_tokens": 500,
                "initial_input_tokens": 200,
                "total_output_tokens": 10,
                "total_tokens": 510,
            },
        },
        "gemini-4-hydrogen",
    )
    assert json.loads(cont_out.completion) == {"key": "hello"}
    assert json.loads(cont_out.message.text) == {"key": "hello"}
    assert cont_out.input_context_tokens == 200
    assert isinstance(cont_out.message.content, list)
    text_part = cont_out.message.content[0]
    assert isinstance(text_part, ContentText) and text_part.citations is not None
    first_cit = text_part.citations[0]
    assert isinstance(first_cit, UrlCitation)
    assert first_cit.cited_text == (12, 14)

    # 3. Single-hop input_context_tokens includes total_tool_use_tokens (matching google.py)
    video_out = interactions_model_output(
        {
            "status": "completed",
            "steps": [
                {"type": "model_output", "content": [{"type": "text", "text": "A"}]}
            ],
            "usage": {
                "total_input_tokens": 7245,
                "total_tool_use_tokens": 32772,
                "total_output_tokens": 10,
                "total_thought_tokens": 50,
                "total_tokens": 40077,
            },
        },
        "gemini-4-hydrogen",
    )
    assert video_out.input_context_tokens == 7245 + 32772

    # 4. Log filter preserves client payloads that lack wire media shape; custom MCP rejects REDACTED
    user_payload: dict[str, Any] = {"type": "document", "data": "keep-me", "id": 7}
    assert interactions_model_call_filter(None, user_payload) == user_payload
    wire_media: dict[str, Any] = {
        "type": "document",
        "data": "JVBERi0=",
        "mime_type": "application/pdf",
    }
    assert interactions_model_call_filter(None, wire_media) == {
        "type": "document",
        "data": BASE_64_DATA_REMOVED,
        "mime_type": "application/pdf",
    }
    # Raw dict mcp_server options reject headers so secrets never land in ToolInfo dumps.
    with pytest.raises(ValueError, match="mcp_server_http"):
        interactions_tools(
            [
                ToolInfo(
                    name="custom_mcp",
                    description="mcp",
                    options={
                        "type": "mcp_server",
                        "name": "srv",
                        "url": "https://mcp.example.com",
                        "headers": {"Authorization": "Bearer secret"},
                    },
                )
            ],
            _StubModelInfo("gemini-4-hydrogen"),
        )

    # Non-chainable stored statuses never stamp google_interactions_id on messages.
    for non_chainable in (
        "cancelled",
        "incomplete",
        "requires_continuation",
        "in_progress",
        "queued",
    ):
        nc_out = interactions_model_output(
            {
                "id": f"int_{non_chainable}",
                "status": non_chainable,
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "part"}],
                    }
                ],
            },
            "gemini-4-hydrogen",
            is_stored=True,
            prior_messages=[ChatMessageUser(content="hi")],
            chain_scope="gemini|gemini-4-hydrogen|||",
        )
        assert nc_out.message.metadata is None

    # Context overflow ignores output-cap phrasing mentioning max_output_tokens.
    assert not is_interactions_context_overflow(
        "invalid_request",
        "max_output_tokens exceeds maximum number of tokens (65536).",
    )


def test_chain_scope_redacts_and_hashes_url_userinfo_and_validates_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scope is a SHA-256 digest of redacted URL; empty chain state & system edits fail."""
    from types import SimpleNamespace

    def _fake_client(base_url: str) -> Any:
        return SimpleNamespace(
            vertexai=False,
            _api_client=SimpleNamespace(
                _http_options=SimpleNamespace(base_url=base_url),
                project=None,
                location=None,
            ),
        )

    scope_a = build_chain_scope(
        _fake_client("https://alice:s3cr3t@proxy.example.com/api"), "gemini-4-hydrogen"
    )
    scope_b = build_chain_scope(
        _fake_client("https://bob:other@proxy.example.com/api"), "gemini-4-hydrogen"
    )
    assert len(scope_a) == 64
    assert "s3cr3t" not in scope_a
    assert "proxy.example.com" not in scope_a
    assert scope_a == scope_b

    # Empty {} chain state fails validation.
    empty_state_msgs: list[ChatMessage] = [
        ChatMessageUser(content="u1"),
        ChatMessageAssistant(
            content="a1",
            model="gemini-4-hydrogen",
            metadata={
                INTERACTIONS_RESPONSE_ID_KEY: "int_1",
                INTERACTIONS_CHAIN_STATE_KEY: {},
            },
        ),
        ChatMessageUser(content="u2"),
    ]
    assert (
        resolve_stateful_chain(
            empty_state_msgs, chain_scope=scope_a
        ).previous_interaction_id
        is None
    )

    # Editing ChatMessageSystem invalidates prefix hash.
    prior: list[ChatMessage] = [
        ChatMessageSystem(content="You are helpful."),
        ChatMessageUser(content="u1"),
    ]
    reply = ChatMessageAssistant(content="a1", model="gemini-4-hydrogen")
    stamp_stored_interaction_message(
        reply, interaction_id="int_sys", prior_messages=prior, chain_scope=scope_a
    )
    assert (
        resolve_stateful_chain(
            [*prior, reply, ChatMessageUser(content="u2")], chain_scope=scope_a
        ).previous_interaction_id
        == "int_sys"
    )
    edited_prior: list[ChatMessage] = [
        ChatMessageSystem(content="You are terse."),
        ChatMessageUser(content="u1"),
    ]
    assert compute_messages_chain_hash([*prior, reply]) != compute_messages_chain_hash(
        [*edited_prior, reply]
    )
    _logger_mod._warned.clear()
    with caplog.at_level(logging.WARNING):
        fallback = resolve_stateful_chain(
            [*edited_prior, reply, ChatMessageUser(content="u2")],
            explicit_previous_interaction_id="int_sys",
            chain_scope=scope_a,
        )
    assert fallback.previous_interaction_id is None
    assert any("previous_interaction_id" in r.message for r in caplog.records)


def test_falsy_tool_options_bash_replay_and_no_function_call_signature() -> None:
    """Falsy options stay client functions; bash lang preserved; no fc signature key."""
    g4 = _StubModelInfo("gemini-4-hydrogen")
    tools = [
        ToolInfo(name="t_url", description="u", options={"url_context": False}),
        ToolInfo(name="t_maps", description="m", options={"google_maps": None}),
        ToolInfo(name="t_fs", description="f", options={"file_search": False}),
    ]
    wire = interactions_tools(tools, g4)
    assert [t["type"] for t in wire] == ["function", "function", "function"]

    # Cross-replay code_execution preserves `bash` verbatim.
    bash_msg = ChatMessageAssistant(
        content=[
            ContentToolUse(
                tool_type="code_execution",
                id="ce_bash",
                name="bash",
                arguments="echo hi",
                result="hi\n",
            )
        ]
    )
    bash_steps, _ = interactions_input_steps([bash_msg], g4)
    assert bash_steps[0]["arguments"] == {"language": "bash", "code": "echo hi"}

    # Replayed function_call never emits undocumented `signature`; emits thought anchor.
    anchor_msg = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="",
                signature="anchor_thought_sig",
                redacted=True,
                internal={
                    GEMINI_FUNCTION_CALL_ID_KEY: "c1",
                    GEMINI_FUNCTION_KEY: "lookup",
                },
            )
        ],
        tool_calls=[ToolCall(id="c1", function="lookup", arguments={"q": "x"})],
    )
    fc_steps, _ = interactions_input_steps([anchor_msg], g4)
    assert fc_steps[0] == {"type": "thought", "signature": "anchor_thought_sig"}
    assert fc_steps[1]["type"] == "function_call"
    assert "signature" not in fc_steps[1]


def test_vertex_flash_project_audio_filter_zero_arg_to_dict_and_continued_usage() -> (
    None
):
    """Verify minimal thinking path segment, audio redaction, to_dict safety, and usage."""
    # Vertex project containing "flash" must NOT grant gemini-2.5-pro minimal thinking.
    vertex_pro = _StubModelInfo(
        "projects/my-flash-project/locations/global/publishers/google/models/gemini-2.5-pro"
    )
    cfg = interactions_generation_config(
        GenerateConfig(reasoning_effort="minimal"), [], "auto", vertex_pro
    )
    assert cfg.generation_config["thinking_level"] == "low"

    # AudioContent with channels/sample_rate is redacted; non-MIME string is kept.
    audio_wire: dict[str, Any] = {
        "type": "audio",
        "data": "UklGRg==",
        "mime_type": "audio/pcm",
        "channels": 1,
        "sample_rate": 24000,
    }
    filtered_audio = interactions_model_call_filter(None, audio_wire)
    assert isinstance(filtered_audio, dict)
    assert filtered_audio["data"] == BASE_64_DATA_REMOVED
    non_mime: dict[str, Any] = {
        "type": "document",
        "data": "plain-text",
        "mime_type": "text",
    }
    assert interactions_model_call_filter(None, non_mime) == non_mime

    # Zero-arg to_dict() object must not raise TypeError in serialize_interactions_obj.
    class _ZeroArgToDict:
        def to_dict(self) -> dict[str, str]:
            return {"k": "v"}

        def __str__(self) -> str:
            return "zero-arg"

    assert serialize_interactions_obj(_ZeroArgToDict()) == "zero-arg"

    # Merged unary continuation uses hop-1 initial_input_tokens without multi-hop tool_use sum; missing -> None.
    merged_out = interactions_model_output(
        {
            "status": "completed",
            "continuation_ids": ["h1", "h2"],
            "steps": [
                {"type": "model_output", "content": [{"type": "text", "text": "x"}]}
            ],
            "usage": {
                "initial_input_tokens": 200,
                "total_input_tokens": 500,
                "total_tool_use_tokens": 45,
                "total_output_tokens": 10,
                "total_tokens": 555,
            },
        },
        "gemini-4-hydrogen",
    )
    assert merged_out.input_context_tokens == 200

    unmeasured_out = interactions_model_output(
        {
            "status": "completed",
            "continuation_ids": ["h1", "h2"],
            "steps": [
                {"type": "model_output", "content": [{"type": "text", "text": "x"}]}
            ],
            "usage": {
                "total_input_tokens": 500,
                "total_output_tokens": 10,
                "total_tokens": 510,
            },
        },
        "gemini-4-hydrogen",
    )
    assert unmeasured_out.input_context_tokens is None


def test_chain_hash_ignores_tool_call_view_and_normalizes_enum_and_set() -> None:
    from enum import Enum, IntEnum

    from inspect_ai.tool._tool_call import ToolCallContent

    class _Color(str, Enum):
        RED = "red"

    class _Level(IntEnum):
        HIGH = 3

    prior: list[ChatMessage] = [ChatMessageUser(content="run cmd")]
    assistant = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(
                id="tc_1",
                function="bash",
                arguments={"cmd": "ls", "color": _Color.RED, "tags": {"b", "a"}},
            )
        ],
    )
    stamp_stored_interaction_message(
        assistant,
        interaction_id="int_prev",
        prior_messages=prior,
        chain_scope="gemini:gemini-4-hydrogen",
    )

    # Model._generate() populates tool_call.view in place after generate() returns.
    assert assistant.tool_calls is not None
    assistant.tool_calls[0].view = ToolCallContent(
        title="bash", format="markdown", content="```bash\nls\n```"
    )
    next_messages: list[ChatMessage] = [
        *prior,
        assistant,
        ChatMessageTool(content="ok", tool_call_id="tc_1", function="bash"),
    ]
    resolved = resolve_stateful_chain(
        next_messages, chain_scope="gemini:gemini-4-hydrogen"
    )
    assert resolved.previous_interaction_id == "int_prev"
    assert resolved.resumed_from_index == 1

    # Enum and set values hash identically to their JSON-equivalent primitives/lists.
    msg_a = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(
                id="tc_e",
                function="f",
                arguments={"c": _Color.RED, "lvl": _Level.HIGH, "s": {"b", "a"}},
            )
        ],
    )
    msg_b = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(
                id="tc_e",
                function="f",
                arguments={"c": "red", "lvl": 3, "s": ["a", "b"]},
            )
        ],
    )
    assert compute_messages_chain_hash([msg_a]) == compute_messages_chain_hash([msg_b])

    # Non-wire execution_id and cache_breakpoint fields are excluded (matching _cache.py).
    tool_with_exec = ChatMessageTool(
        content="ok", tool_call_id="tc_1", function="bash", execution_id="exec_1"
    )
    tool_without_exec = ChatMessageTool(
        content="ok", tool_call_id="tc_1", function="bash", execution_id=None
    )
    tool_changed = ChatMessageTool(
        content="changed", tool_call_id="tc_1", function="bash", execution_id="exec_1"
    )
    assert compute_messages_chain_hash([tool_with_exec]) == compute_messages_chain_hash(
        [tool_without_exec]
    )
    assert compute_messages_chain_hash([tool_with_exec]) != compute_messages_chain_hash(
        [tool_changed]
    )

    user_cached = ChatMessageUser(
        content=[ContentText(text="prompt", cache_breakpoint=True)]
    )
    user_uncached = ChatMessageUser(
        content=[ContentText(text="prompt", cache_breakpoint=None)]
    )
    user_changed = ChatMessageUser(
        content=[ContentText(text="other", cache_breakpoint=True)]
    )
    assert compute_messages_chain_hash([user_cached]) == compute_messages_chain_hash(
        [user_uncached]
    )
    assert compute_messages_chain_hash([user_cached]) != compute_messages_chain_hash(
        [user_changed]
    )


def test_duplicate_call_id_safety_decision_and_orphan_call_id_isolation() -> None:
    g4 = _StubModelInfo("gemini-4-hydrogen")
    parsed = interactions_model_output(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "function_call",
                    "id": "dup_1",
                    "name": "click_at",
                    "arguments": {"x": 1, "y": 2},
                },
                {
                    "type": "function_call",
                    "id": "dup_1",
                    "name": "click_at",
                    "arguments": {
                        "x": 3,
                        "y": 4,
                        "safety_decision": {"decision": "require_confirmation"},
                    },
                },
            ],
        },
        "gemini-4-hydrogen",
    )
    assistant = parsed.choices[0].message
    # First tool result has an unrelated non-empty id and must NOT consume a flagged call by name.
    messages: list[ChatMessage] = [
        ChatMessageUser(content="go"),
        assistant,
        ChatMessageTool(content="orphan", tool_call_id="other_id", function="click_at"),
        ChatMessageTool(content="first", tool_call_id="dup_1", function="click_at"),
        ChatMessageTool(content="second", tool_call_id="dup_1", function="click_at"),
    ]
    steps, _ = interactions_input_steps(messages, g4)
    results = [s for s in steps if s.get("type") == "function_result"]
    assert len(results) == 3
    assert "safety_acknowledgement" not in str(results[0]["result"])
    assert "safety_acknowledgement" not in str(results[1]["result"])
    assert results[2]["result"] == {
        "output": "second",
        "safety_acknowledgement": "true",
    }


def test_safety_settings_validation_enum_serialization_and_google_model_name() -> None:
    from enum import Enum, IntEnum

    class _StrEnum(str, Enum):
        ALPHA = "alpha"

    class _NumEnum(IntEnum):
        TWO = 2

    # Explicit "unspecified" is still omitted.
    assert interactions_safety_settings({"harassment": "unspecified"}) == []
    assert (
        interactions_safety_settings(
            [{"category": "harm_category_unspecified", "threshold": "off"}]
        )
        == []
    )
    # Missing, empty, or non-string category/threshold raise ValueError.
    bad_inputs: list[Any] = [
        [{"category": "", "threshold": "off"}],
        [{"category": "harassment", "threshold": ""}],
        [{"category": "harassment"}],
        [{"category": 123, "threshold": "off"}],
        [{"category": "harassment", "threshold": None}],
        {"": "off"},
        {"harassment": "   "},
    ]
    for bad in bad_inputs:
        with pytest.raises(ValueError):
            interactions_safety_settings(bad)

    # (str, Enum) and IntEnum unwrap cleanly.
    serialized = serialize_interactions_obj({"s": _StrEnum.ALPHA, "n": _NumEnum.TWO})
    assert serialized == {"s": "alpha", "n": 2}
    assert type(serialized["s"]) is str
    assert type(serialized["n"]) is int

    # Full Vertex publisher paths and deep-research agents are recognized as Google models.
    assert is_google_model_name(
        "projects/p1/locations/global/publishers/google/models/gemini-4-hydrogen"
    )
    assert is_google_model_name(
        "projects/p1/locations/us-central1/models/gemini-2.5-flash"
    )
    assert is_google_model_name("deep-research-pro-preview-12-2025")
    assert not is_google_model_name("claude-sonnet-4-6")


def test_raw_dict_mcp_server_always_rejected_even_without_headers() -> None:
    g4 = _StubModelInfo("gemini-4-hydrogen")
    with pytest.raises(ValueError, match="mcp_server_http"):
        interactions_tools(
            [
                ToolInfo(
                    name="raw_mcp",
                    description="mcp",
                    options={
                        "type": "mcp_server",
                        "name": "srv",
                        "url": "https://mcp.example.com",
                    },
                )
            ],
            g4,
        )


def test_media_filter_covers_sdk_media_fields_and_redacts_annotations_and_rate() -> (
    None
):
    from google.genai._gaos.types.interactions import (
        audiocontent,
        audiodelta,
        documentcontent,
        imagecontent,
        videocontent,
    )

    from inspect_ai.model._providers._google_interactions_common import _MEDIA_WIRE_KEYS

    for cls in (
        imagecontent.ImageContent,
        audiocontent.AudioContent,
        audiodelta.AudioDelta,
        videocontent.VideoContent,
        documentcontent.DocumentContent,
    ):
        assert set(cls.model_fields.keys()) <= _MEDIA_WIRE_KEYS, cls.__name__

    annotated_img: dict[str, Any] = {
        "type": "image",
        "data": "iVBORw0KGgo=",
        "mime_type": "image/png",
        "annotations": [{"type": "url_citation", "url": "https://example.com"}],
    }
    redacted_img = interactions_model_call_filter(None, annotated_img)
    assert isinstance(redacted_img, dict)
    assert redacted_img["data"] == BASE_64_DATA_REMOVED

    rate_audio: dict[str, Any] = {
        "type": "audio",
        "data": "UklGRg==",
        "mime_type": "audio/pcm",
        "rate": 16000,
    }
    redacted_audio = interactions_model_call_filter(None, rate_audio)
    assert isinstance(redacted_audio, dict)
    assert redacted_audio["data"] == BASE_64_DATA_REMOVED


def test_chain_scope_binds_api_key_version_and_quota_project_and_digest_edge_cases() -> (
    None
):
    from enum import Enum

    class _Key(str, Enum):
        ALPHA = "val_a"

    def _client(
        *,
        api_key: str | None = None,
        api_version: str | None = "v1beta",
        quota_project: str | None = None,
    ) -> SimpleNamespace:
        headers = {"x-goog-user-project": quota_project} if quota_project else {}
        return SimpleNamespace(
            vertexai=False,
            _api_client=SimpleNamespace(
                api_key=api_key,
                project=None,
                location=None,
                _http_options=SimpleNamespace(
                    base_url="https://generativelanguage.googleapis.com",
                    api_version=api_version,
                    headers=headers,
                ),
            ),
        )

    base = build_chain_scope(_client(api_key="key-a"), "gemini-4-hydrogen")
    assert base != build_chain_scope(_client(api_key="key-b"), "gemini-4-hydrogen")
    assert base != build_chain_scope(
        _client(api_key="key-a", api_version="v1alpha"), "gemini-4-hydrogen"
    )
    assert build_chain_scope(
        _client(quota_project="proj-a"), "gemini-4-hydrogen"
    ) != build_chain_scope(_client(quota_project="proj-b"), "gemini-4-hydrogen")

    # Lone surrogate does not raise, Enum dict keys match string value, colliding set {1, "1"} hashes cleanly.
    surrogate_hash = compute_messages_chain_hash([ChatMessageUser(content="a\ud800b")])
    assert len(surrogate_hash) == 64

    msg_enum_key = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(id="c1", function="f", arguments={_Key.ALPHA: 1, "s": {1, "1"}})
        ],
    )
    msg_str_key = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(id="c1", function="f", arguments={"val_a": 1, "s": {1, "1"}})
        ],
    )
    assert compute_messages_chain_hash([msg_enum_key]) == compute_messages_chain_hash(
        [msg_str_key]
    )


def test_interleaved_multimodal_tool_result_preserves_order_and_recovered_safety_decision() -> (
    None
):
    from inspect_ai.model._compaction.edit import TOOL_RESULT_REMOVED
    from inspect_ai.model._providers._google_interactions_common import (
        INTERACTIONS_SAFETY_DECISION_KEY,
        classify_interactions_error_code,
        extract_error_usage,
    )
    from inspect_ai.model._providers.google import parts_from_server_tool_use

    g4 = _StubModelInfo("gemini-4-hydrogen")
    png_uri = "data:image/png;base64,iVBORw0KGgo="
    tool_msg = ChatMessageTool(
        content=[
            ContentText(text="before"),
            ContentImage(image=png_uri),
            ContentText(text="after"),
        ],
        tool_call_id="t1",
        function="inspect_page",
    )
    steps, _ = interactions_input_steps([tool_msg], g4)
    assert [(item["type"], item.get("text")) for item in steps[0]["result"]] == [
        ("text", "before"),
        ("image", None),
        ("text", "after"),
    ]

    # Recovered malformed raw tool arguments still strip and flag safety_decision.
    out = interactions_model_output(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {
                    "type": "function_call",
                    "id": "m1",
                    "name": "do_it",
                    RAW_TOOL_ARGUMENTS_KEY: '{"x": 1, "safety_decision": {"decision": "require_confirmation"}}"',
                }
            ],
        },
        "gemini-4-hydrogen",
    )
    msg = out.choices[0].message
    assert msg.tool_calls is not None
    assert "safety_decision" not in msg.tool_calls[0].arguments
    assert isinstance(msg.content, list)
    anchor = msg.content[0]
    assert isinstance(anchor, ContentReasoning) and isinstance(anchor.internal, dict)
    assert anchor.internal.get(INTERACTIONS_SAFETY_DECISION_KEY) is True

    # Deeply nested JSON inside list result does not raise RecursionError during safety ack.
    deep_json = '{"a":' * 1500 + "1" + "}" * 1500
    deep_step: dict[str, Any] = {
        "type": "function_result",
        "call_id": "m1",
        "result": [{"type": "text", "text": deep_json}],
        "is_error": False,
    }
    _apply_safety_acknowledgement(deep_step)
    assert "safety_acknowledgement" in deep_step["result"][0]["text"]

    # Duplicate call_id keeps thought signature after compaction clears standalone thought blocks.
    dup_out = interactions_model_output(
        {
            "status": "requires_action",
            "model": "gemini-4-hydrogen",
            "steps": [
                {"type": "thought", "signature": "c2lnMQ=="},
                {
                    "type": "function_call",
                    "id": "dup",
                    "name": "f",
                    "arguments": {"a": 1},
                },
                {
                    "type": "function_call",
                    "id": "dup",
                    "name": "f",
                    "arguments": {"a": 2},
                },
            ],
        },
        "gemini-4-hydrogen",
    )
    dup_msg = dup_out.choices[0].message
    assert isinstance(dup_msg.content, list)
    compacted_content = [
        c
        for c in dup_msg.content
        if not (
            isinstance(c, ContentReasoning)
            and isinstance(c.internal, dict)
            and c.internal.get(INTERACTIONS_THOUGHT_KEY)
        )
    ]
    compacted_msg = dup_msg.model_copy(update={"content": compacted_content})
    replayed, _ = interactions_input_steps([compacted_msg], g4)
    assert [s["type"] for s in replayed] == [
        "thought",
        "function_call",
        "function_call",
    ]
    assert replayed[0]["signature"] == "c2lnMQ=="

    # Cross-replay of cleared code_execution honors TOOL_RESULT_REMOVED and code=None.
    cleared_tool = ContentToolUse(
        tool_type="code_execution",
        id="ce1",
        name="code_execution",
        arguments="",
        result=TOOL_RESULT_REMOVED,
        internal={
            "interactions_steps": [
                {
                    "type": "code_execution_call",
                    "id": "ce1",
                    "arguments": {"code": None, "language": None},
                },
                {
                    "type": "code_execution_result",
                    "call_id": "ce1",
                    "result": "secret-output",
                },
            ]
        },
    )
    parts = parts_from_server_tool_use(cleared_tool)
    assert parts[0].executable_code is not None
    assert parts[0].executable_code.code == ""
    assert parts[1].code_execution_result is not None
    assert parts[1].code_execution_result.output == TOOL_RESULT_REMOVED

    # extract_error_usage falls back from empty error.usage to sibling usage; 529 is retryable.
    assert extract_error_usage(
        {"error": {"code": "safety", "usage": {}}, "usage": {"total_input_tokens": 50}}
    ) == {"total_input_tokens": 50}
    c529 = classify_interactions_error_code("529", "overloaded")
    assert c529.retryable is True and c529.rate_limit is False
