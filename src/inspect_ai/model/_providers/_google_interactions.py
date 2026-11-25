"""Pure synchronous protocol conversion for Google Gemini Interactions API.

Converts between Inspect AI types (`ChatMessage`, `ToolInfo`, `ToolChoice`,
`GenerateConfig`, `SafetySettingDict`, `ModelOutput`, `ModelUsage`, `Citation`)
and the GA `google.genai.interactions` wire payloads for both the Gemini
Developer API and Vertex AI.
"""

from __future__ import annotations

import base64
import json
import mimetypes
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from logging import getLogger
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import urlparse

from google.genai._gaos.types import (
    UNSET,
    UNSET_SENTINEL,
    UnrecognizedInt,
    UnrecognizedStr,
)
from google.genai.types import (
    FunctionCall,
    HarmBlockThreshold,
    HarmCategory,
    SafetySetting,
    SafetySettingDict,
)
from pydantic import BaseModel as PydanticBaseModel
from pydantic import JsonValue

from inspect_ai._util.citation import (
    Citation,
    ContentCitation,
    DocumentCitation,
    DocumentRange,
    UrlCitation,
)
from inspect_ai._util.constants import BASE_64_DATA_REMOVED
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentAudioFormat,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
    ContentVideoFormat,
)
from inspect_ai._util.images import as_data_uri, inline_media_data
from inspect_ai._util.logger import warn_once
from inspect_ai._util.url import is_data_uri, is_http_url
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._compaction.edit import TOOL_RESULT_REMOVED, is_result_cleared
from inspect_ai.model._generate_config import GenerateConfig, image_output_config
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    StopCategory,
    StopDetails,
    StopReason,
    collect_stop_details,
)
from inspect_ai.tool import ToolCall, ToolChoice, ToolFunction, ToolInfo
from inspect_ai.tool._mcp._remote import is_mcp_server_tool, mcp_server_config
from inspect_ai.tool._tool_info import REDACTED
from inspect_ai.tool._tools._computer._computer import is_computer_tool_info
from inspect_ai.util._json import json_schema_dump

from ._google_computer_use import (
    gemini_replay_action_name,
    gemini_replay_args,
    maybe_computer_use_tool,
    tool_call_from_gemini_computer_action,
)
from ._google_computer_use_name import GEMINI_COMPUTER_ACTIONS
from ._google_reasoning import (
    GEMINI_COMPUTER_ACTION_KEY,
    GEMINI_COMPUTER_ARGS_KEY,
    GEMINI_FUNCTION_CALL_ID_KEY,
    GEMINI_FUNCTION_KEY,
    gemini_anchor_fits,
    gemini_anchors_with_functions,
    gemini_computer_actions,
    gemini_computer_calls,
    gemini_shared_call_ids,
    gemini_thinking_level,
)

logger = getLogger(__name__)

_WARN_SCOPE: ContextVar[set[str] | None] = ContextVar(
    "_interactions_warn_scope", default=None
)


@contextmanager
def interactions_warn_scope(warned: set[str] | None) -> Iterator[None]:
    """Scope warning deduplication to a single `GoogleGenAIAPI` instance."""
    if warned is None:
        yield
        return
    token = _WARN_SCOPE.set(warned)
    try:
        yield
    finally:
        _WARN_SCOPE.reset(token)


def warn_interactions_once(message: str) -> None:
    """Warn once per active `GoogleGenAIAPI` instance, or process-wide when unscoped."""
    scope = _WARN_SCOPE.get()
    if scope is not None:
        if message not in scope:
            scope.add(message)
            logger.warning(message)
        return
    warn_once(logger, message)


# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

SKIP_THOUGHT_SIGNATURE_VALIDATOR = "skip_thought_signature_validator"
"""Sentinel signature for unsigned function calls on Gemini 3+ models."""

INTERACTIONS_STEPS_KEY = "interactions_steps"
"""Key in `ContentToolUse.internal` storing raw server-tool steps for replay."""

INTERACTIONS_THOUGHT_KEY = "google_interactions_thought"
"""Key in `ContentReasoning.internal` marking native Interactions thought steps."""

INTERACTIONS_RESPONSE_ID_KEY = "google_interactions_id"
"""Key in `ChatMessageAssistant.metadata` storing the interaction id for chaining."""

INTERACTIONS_CALL_POSITIONS_KEY = "google_interactions_call_positions"
"""Key in `ChatMessageAssistant.metadata` storing interleaved function_call positions."""

# ---------------------------------------------------------------------------
# Internal Constants & Lookup Tables
# ---------------------------------------------------------------------------

_UNSET_TYPE: type[Any] = type(UNSET)

_MEDIA_TYPES = frozenset({"image", "audio", "video", "document"})

_VIDEO_MIME_BY_FORMAT: dict[ContentVideoFormat, str] = {
    "mp4": "video/mp4",
    "mpeg": "video/mpeg",
    "mov": "video/mov",
}

_IMAGE_DETAIL_TO_RESOLUTION: dict[str, str] = {
    "low": "low",
    "high": "high",
    "original": "ultra_high",
}

_VALID_HARM_CATEGORIES: frozenset[str] = frozenset(
    {
        "hate_speech",
        "dangerous_content",
        "harassment",
        "sexually_explicit",
        "civic_integrity",
        "image_hate",
        "image_dangerous_content",
        "image_harassment",
        "image_sexually_explicit",
        "jailbreak",
    }
)

_GEMINI_API_HARM_CATEGORIES: frozenset[str] = frozenset(
    {
        "hate_speech",
        "dangerous_content",
        "harassment",
        "sexually_explicit",
        "jailbreak",
    }
)

_VALID_HARM_THRESHOLDS: frozenset[str] = frozenset(
    {
        "block_low_and_above",
        "block_medium_and_above",
        "block_only_high",
        "block_none",
        "off",
    }
)

_VALID_HARM_METHODS: frozenset[str] = frozenset({"severity", "probability"})

_FOREIGN_MODEL_MARKERS: tuple[str, ...] = (
    "claude",
    "anthropic",
    "gpt-",
    "openai/",
    "o1-",
    "o3-",
    "o4-",
    "grok",
    "mistral",
    "llama",
    "deepseek",
    "qwen",
    "command-",
)

_FOREIGN_INTERNAL_KEYS: frozenset[str] = frozenset(
    {
        "anthropic",
        "openai",
        "bedrock",
        "encrypted_content",
        "reasoning_id",
        "thinking_signature",
    }
)

_SAFETY_ERROR_MARKERS: tuple[str, ...] = (
    "safety",
    "content_filter",
    "content_blocked",
    "input blocked",
    "blocked by gemini",
    "prohibited",
    "recitation",
    "blocklist",
    "spii",
    "refusal",
    "policy_violation",
)

_CONTEXT_LENGTH_ERROR_MARKERS: tuple[str, ...] = (
    "context_length",
    "max_context",
    "token_limit",
    "too_long",
    "exceeds_context",
    "input_too_large",
    "prompt_too_long",
    "context_window",
)

_BASIC_USAGE_KEYS: frozenset[str] = frozenset(
    {
        "total_input_tokens",
        "total_cached_tokens",
        "total_output_tokens",
        "total_thought_tokens",
        "total_tokens",
    }
)

InspectToolType = Literal["web_search", "mcp_call", "code_execution"]


class _ServerToolSpec(NamedTuple):
    result_type: str
    tool_type: InspectToolType
    default_name: str


_SERVER_TOOL_CALL_SPECS: dict[str, _ServerToolSpec] = {
    "google_search_call": _ServerToolSpec(
        "google_search_result", "web_search", "google_search"
    ),
    "code_execution_call": _ServerToolSpec(
        "code_execution_result", "code_execution", "code_execution"
    ),
    "url_context_call": _ServerToolSpec(
        "url_context_result", "web_search", "url_context"
    ),
    "google_maps_call": _ServerToolSpec(
        "google_maps_result", "web_search", "google_maps"
    ),
    "file_search_call": _ServerToolSpec(
        "file_search_result", "web_search", "file_search"
    ),
    "mcp_server_tool_call": _ServerToolSpec(
        "mcp_server_tool_result", "mcp_call", "mcp_server_tool"
    ),
    "retrieval_call": _ServerToolSpec("retrieval_result", "web_search", "retrieval"),
    "tool_search_call": _ServerToolSpec(
        "tool_search_result", "web_search", "tool_search"
    ),
    "processing_call": _ServerToolSpec(
        "processing_result", "code_execution", "processing"
    ),
}

_SERVER_TOOL_RESULT_SPECS: dict[str, _ServerToolSpec] = {
    spec.result_type: spec for spec in _SERVER_TOOL_CALL_SPECS.values()
}

# ---------------------------------------------------------------------------
# Public Protocol & Return Types
# ---------------------------------------------------------------------------


class InteractionsModelInfo(Protocol):
    """Model capability surface required by Interactions API conversion.

    Mirrors `ResponsesModelInfo` in `inspect_ai.model._openai_responses`.
    """

    def service_model_name(self) -> str: ...
    def model_family(self) -> str: ...
    def is_vertex(self) -> bool: ...
    def is_latest(self) -> bool: ...
    def is_gemini(self) -> bool: ...
    def is_gemini_1_5(self) -> bool: ...
    def is_gemini_2_0(self) -> bool: ...
    def is_gemini_2_5(self) -> bool: ...
    def is_gemini_3_plus(self) -> bool: ...
    def is_gemini_thinking(self) -> bool: ...
    def is_gemini_thinking_only(self) -> bool: ...
    def supports_minimal_thinking(self) -> bool: ...
    def supports_xhigh_thinking(self) -> bool: ...


class InteractionsInputSteps(NamedTuple):
    """Converted Interactions input steps and extracted system instruction."""

    steps: list[dict[str, Any]]
    system_instruction: str | None


class InteractionsConfigParams(NamedTuple):
    """Converted Interactions generation_config and response_format payloads."""

    generation_config: dict[str, Any]
    response_format: dict[str, Any] | list[dict[str, Any]] | None


class StatefulChainSlice(NamedTuple):
    """Resolved previous_interaction_id and unsent trailing messages."""

    previous_interaction_id: str | None
    messages: list[ChatMessage]
    resumed_from_index: int | None


class ResolvedStoreMode(NamedTuple):
    """Resolved effective store/background flags and fallback reason for a request."""

    store: bool
    background: bool
    previous_interaction_id: str | None
    fallback_reason: str | None


# ---------------------------------------------------------------------------
# Serialization, Redaction & Vertex Struct Helpers
# ---------------------------------------------------------------------------


def _is_unset(value: Any) -> bool:
    """Return True if value is Speakeasy's UNSET object or UNSET_SENTINEL string."""
    if value is UNSET or isinstance(value, _UNSET_TYPE):
        return True
    return isinstance(value, str) and value == UNSET_SENTINEL


def _attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    """Read an attribute or mapping key safely, treating UNSET as default."""
    if obj is None or _is_unset(obj):
        return default
    if isinstance(obj, Mapping):
        val = obj.get(name, default)
    else:
        val = getattr(obj, name, default)
    if _is_unset(val):
        return default
    return val


def _as_str(value: Any) -> str | None:
    """Convert a string-like value (including UnrecognizedStr) to plain str."""
    if value is None or _is_unset(value):
        return None
    if isinstance(value, UnrecognizedStr):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def serialize_interactions_obj(obj: Any) -> Any:
    """Serialize Speakeasy `_gaos` models and nested containers to JSON-safe values.

    Checks `UNSET` and `UNSET_SENTINEL` before calling `.to_dict(mode="json")`
    because `UNSET.to_dict(mode="json")` itself emits `UNSET_SENTINEL`. Strips
    sentinel keys/elements recursively, emits wire aliases (e.g. `schema_` ->
    `"schema"`), preserves `model_extra`, unwraps `Unknown*` fallbacks, and
    coerces `UnrecognizedStr` / `UnrecognizedInt` to plain primitives.
    """
    if _is_unset(obj):
        return None
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, UnrecognizedStr):
        return str(obj)
    if isinstance(obj, UnrecognizedInt):
        return int(obj)
    if isinstance(obj, (int, float, str)):
        return obj
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode("ascii")
    if isinstance(obj, Enum):
        return serialize_interactions_obj(obj.value)

    to_dict_fn = getattr(obj, "to_dict", None)
    if callable(to_dict_fn):
        dumped = to_dict_fn(mode="json")
        return serialize_interactions_obj(dumped)

    if isinstance(obj, PydanticBaseModel):
        return serialize_interactions_obj(obj.model_dump(mode="json"))

    if isinstance(obj, Mapping):
        result: dict[str, Any] = {}
        for k, v in obj.items():
            if _is_unset(v):
                continue
            result[str(k)] = serialize_interactions_obj(v)
        return result

    if isinstance(obj, (list, tuple)):
        return [serialize_interactions_obj(item) for item in obj if not _is_unset(item)]

    return str(obj)


def _contains_nested_empty_list(value: Any) -> bool:
    """Return True if value is or recursively contains an empty list/tuple `[]`."""
    if isinstance(value, (list, tuple)):
        return len(value) == 0 or any(_contains_nested_empty_list(v) for v in value)
    if isinstance(value, dict):
        return any(_contains_nested_empty_list(v) for v in value.values())
    return False


def sanitize_vertex_struct_value(value: Any, *, is_vertex: bool) -> Any:
    """Protect Vertex AI protobuf `Struct` fields against nested empty arrays `[]`.

    Vertex AI rejects `dict` values containing nested empty lists `[]` inside
    protobuf `Struct` payloads (such as `function_result.result`) with HTTP 400.
    When `is_vertex` is True and `value` is a `dict` containing any nested `[]`,
    this serializes the dict to a compact JSON string so empty-array semantics
    are preserved losslessly for the model without triggering a `Struct` error.
    """
    if is_vertex and isinstance(value, dict) and _contains_nested_empty_list(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def interactions_model_call_filter(
    key: JsonValue | None, value: JsonValue
) -> JsonValue:
    """Redact inline base64 media payloads in Interactions `ModelCall` logs."""
    del key
    if isinstance(value, dict):
        media_type = value.get("type")
        media_data = value.get("data")
        if (
            isinstance(media_type, str)
            and media_type in _MEDIA_TYPES
            and isinstance(media_data, str)
            and len(media_data) > 0
        ):
            return {**value, "data": BASE_64_DATA_REMOVED}
    return value


def redact_interactions_mcp_tools(request: dict[str, Any]) -> dict[str, Any]:
    """Redact `headers` values in `tools[type='mcp_server']` without mutating input.

    Returns `request` itself when there is nothing to redact; otherwise returns
    a shallow copy with redacted tool headers.
    """

    def _has_headers(tool: Any) -> bool:
        return (
            isinstance(tool, dict)
            and tool.get("type") == "mcp_server"
            and isinstance(tool.get("headers"), dict)
            and len(tool["headers"]) > 0
        )

    tools = request.get("tools")
    if not isinstance(tools, list) or not any(_has_headers(t) for t in tools):
        return request

    return request | {
        "tools": [
            t | {"headers": {k: REDACTED for k in t["headers"]}}
            if _has_headers(t)
            else t
            for t in tools
        ]
    }


# ---------------------------------------------------------------------------
# Stateful Chaining & Store Mode Resolution
# ---------------------------------------------------------------------------


def _is_foreign_model(model: str | None) -> bool:
    """Return True if `model` identifies a known non-Google provider/model."""
    if not model:
        return False
    model_lower = model.lower()
    if "gemini" in model_lower or "google" in model_lower:
        return False
    return any(marker in model_lower for marker in _FOREIGN_MODEL_MARKERS)


def _message_interaction_id(message: ChatMessage) -> str | None:
    """Extract a non-empty stored interaction ID from a Google assistant message."""
    if not isinstance(message, ChatMessageAssistant) or not isinstance(
        message.metadata, dict
    ):
        return None
    if _is_foreign_model(message.model):
        return None
    for key in (INTERACTIONS_RESPONSE_ID_KEY, "interaction_id"):
        val = message.metadata.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def find_previous_interaction_id(
    messages: Sequence[ChatMessage],
) -> tuple[str | None, int | None]:
    """Backward-scan messages for the latest stored Interactions response ID.

    Returns:
        Tuple of `(interaction_id, index)` for the most recent assistant message
        carrying a non-empty interaction ID, or `(None, None)` if none exists.
    """
    for idx in range(len(messages) - 1, -1, -1):
        interaction_id = _message_interaction_id(messages[idx])
        if interaction_id is not None:
            return interaction_id, idx
    return None, None


def _has_trailing_non_system_messages(
    messages: Sequence[ChatMessage], after_index: int
) -> bool:
    """Return True if there is at least one non-system message after `after_index`."""
    return after_index + 1 < len(messages) and any(
        not isinstance(m, ChatMessageSystem) for m in messages[after_index + 1 :]
    )


def resolve_stateful_chain(
    messages: Sequence[ChatMessage],
    *,
    explicit_previous_interaction_id: str | None = None,
) -> StatefulChainSlice:
    """Resolve `previous_interaction_id` and slice trailing unsent messages.

    When `explicit_previous_interaction_id` is supplied, locates the matching
    assistant message in `messages` and slices all messages strictly after it;
    if the ID is not present in `messages` (or leaves no trailing non-system
    messages), falls back safely to replaying the full message list with
    `previous_interaction_id=None`.

    When `explicit_previous_interaction_id` is None, inspects only the most
    recent `ChatMessageAssistant`. If that assistant message lacks a stored
    Interactions ID (e.g., an unstored/foreign/injected turn) or leaves no
    trailing non-system messages, falls back to full stateless replay.
    """
    msg_list = list(messages)
    if explicit_previous_interaction_id is not None:
        if not explicit_previous_interaction_id:
            return StatefulChainSlice(
                previous_interaction_id=None,
                messages=msg_list,
                resumed_from_index=None,
            )
        for idx in range(len(msg_list) - 1, -1, -1):
            if (
                _message_interaction_id(msg_list[idx])
                == explicit_previous_interaction_id
            ):
                if _has_trailing_non_system_messages(msg_list, idx):
                    return StatefulChainSlice(
                        previous_interaction_id=explicit_previous_interaction_id,
                        messages=msg_list[idx + 1 :],
                        resumed_from_index=idx,
                    )
                break
        return StatefulChainSlice(
            previous_interaction_id=None,
            messages=msg_list,
            resumed_from_index=None,
        )

    for idx in range(len(msg_list) - 1, -1, -1):
        if isinstance(msg_list[idx], ChatMessageAssistant):
            prev_id = _message_interaction_id(msg_list[idx])
            if prev_id is not None and _has_trailing_non_system_messages(msg_list, idx):
                return StatefulChainSlice(
                    previous_interaction_id=prev_id,
                    messages=msg_list[idx + 1 :],
                    resumed_from_index=idx,
                )
            break
    return StatefulChainSlice(
        previous_interaction_id=None,
        messages=msg_list,
        resumed_from_index=None,
    )


def has_mixed_assistant_turn(steps: Sequence[dict[str, Any]]) -> bool:
    """Return True if any assistant turn mixes `model_output` text and `function_call`."""
    has_model_text = False
    has_function_call = False

    for step in steps:
        step_type = step.get("type")
        if step_type in ("user_input", "function_result"):
            has_model_text = False
            has_function_call = False
            continue
        if step_type == "model_output":
            content = step.get("content")
            if isinstance(content, list):
                for item in content:
                    if (
                        isinstance(item, dict)
                        and item.get("type") == "text"
                        and isinstance(item.get("text"), str)
                        and item["text"] != ""
                    ):
                        has_model_text = True
                        break
        elif step_type == "function_call":
            has_function_call = True

        if has_model_text and has_function_call:
            return True

    return False


def resolve_store_mode(
    *,
    interactions_store: bool | None,
    background: bool | None,
    previous_interaction_id: str | None,
    steps: Sequence[dict[str, Any]],
    is_vertex: bool,
) -> ResolvedStoreMode:
    """Resolve effective `store` mode and enforce Vertex mixed-turn safety guard.

    Defaults to `store=False` for stateless replay. Enables `store=True` when
    `interactions_store is True`, `background is True`, or
    `previous_interaction_id` is set. On Vertex AI, falls back to `store=False`
    with a one-time warning when `store=True` without `previous_interaction_id`
    would replay a mixed assistant turn (`model_output` text + `function_call`).
    """
    effective_prev_id = previous_interaction_id or None
    effective_background = bool(background)
    store = bool(
        interactions_store is True
        or effective_background
        or effective_prev_id is not None
    )
    if (
        is_vertex
        and store
        and effective_prev_id is None
        and has_mixed_assistant_turn(steps)
    ):
        if effective_background:
            warn_interactions_once(
                "Vertex AI Interactions API rejects store=True when replaying a "
                "mixed assistant turn (text + function_call) without "
                "previous_interaction_id; falling back to store=False and "
                "disabling background=True."
            )
        else:
            warn_interactions_once(
                "Vertex AI Interactions API rejects store=True when replaying a "
                "mixed assistant turn (text + function_call) without "
                "previous_interaction_id; falling back to store=False."
            )
        return ResolvedStoreMode(
            store=False,
            background=False,
            previous_interaction_id=None,
            fallback_reason="vertex_mixed_assistant_turn",
        )
    return ResolvedStoreMode(
        store=store,
        background=effective_background,
        previous_interaction_id=effective_prev_id,
        fallback_reason=None,
    )


# ---------------------------------------------------------------------------
# Multimodal & Input Step Conversion
# ---------------------------------------------------------------------------


def _is_remote_media_uri(value: str) -> bool:
    """Return True if value is a remote URI accepted directly by Interactions."""
    return is_http_url(value) or value.startswith("gs://") or value.startswith("files/")


def _is_youtube_url(url: str) -> bool:
    """Return True if URL points to YouTube."""
    host = (urlparse(url).hostname or "").lower()
    return host in ("youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com")


def _normalize_video_mime_type(mime_type: str) -> str:
    """Normalize QuickTime MIME type to Interactions `video/mov`."""
    if mime_type.lower() == "video/quicktime":
        return "video/mov"
    return mime_type


def _normalize_processing(processing: Any) -> Any:
    """Normalize media `processing` option to lowercase wire format."""
    if isinstance(processing, str):
        norm = processing.strip().lower()
        return norm or None
    if isinstance(processing, Mapping):
        normalized = serialize_interactions_obj(processing)
        if not isinstance(normalized, dict) or not normalized:
            return None
        raw_type = normalized.get("type")
        if isinstance(raw_type, str):
            norm_type = raw_type.strip().lower()
            if norm_type == "agentic":
                return "agentic"
            if norm_type:
                normalized["type"] = norm_type
        return normalized
    return None


def _media_content_to_dict(
    content: ContentImage | ContentAudio | ContentVideo | ContentDocument,
) -> dict[str, Any]:
    """Convert an Inspect media content block to an Interactions wire dict."""
    internal = content.internal if isinstance(content.internal, dict) else {}

    if isinstance(content, ContentImage):
        item: dict[str, Any] = {"type": "image"}
        if is_data_uri(content.image):
            raw_bytes, mime_type = inline_media_data(content.image, "image")
            item["data"] = base64.b64encode(raw_bytes).decode("ascii")
            item["mime_type"] = mime_type
        elif _is_remote_media_uri(content.image):
            item["uri"] = content.image
            guessed, _ = mimetypes.guess_type(content.image)
            if guessed and guessed.startswith("image/"):
                item["mime_type"] = guessed
        else:
            raw_bytes, mime_type = inline_media_data(content.image, "image")
            item["data"] = base64.b64encode(raw_bytes).decode("ascii")
            item["mime_type"] = mime_type

        resolution = _IMAGE_DETAIL_TO_RESOLUTION.get(content.detail)
        raw_img_res = internal.get("resolution")
        if resolution is None and isinstance(raw_img_res, str) and raw_img_res:
            resolution = raw_img_res.strip().lower()
        if resolution is not None:
            item["resolution"] = resolution
        return item

    if isinstance(content, ContentAudio):
        hint = "audio/mpeg" if content.format == "mp3" else "audio/wav"
        item = {"type": "audio"}
        if is_data_uri(content.audio):
            raw_bytes, mime_type = inline_media_data(
                content.audio, "audio", mime_type_hint=hint
            )
            item["data"] = base64.b64encode(raw_bytes).decode("ascii")
            item["mime_type"] = mime_type
        elif _is_remote_media_uri(content.audio):
            item["uri"] = content.audio
            item["mime_type"] = hint
        else:
            raw_bytes, mime_type = inline_media_data(
                content.audio, "audio", mime_type_hint=hint
            )
            item["data"] = base64.b64encode(raw_bytes).decode("ascii")
            item["mime_type"] = mime_type

        if isinstance(internal.get("channels"), int):
            item["channels"] = internal["channels"]
        if isinstance(internal.get("sample_rate"), int):
            item["sample_rate"] = internal["sample_rate"]
        proc = _normalize_processing(internal.get("processing"))
        if proc is not None:
            item["processing"] = proc
        return item

    if isinstance(content, ContentVideo):
        hint = _VIDEO_MIME_BY_FORMAT[content.format]
        item = {"type": "video"}
        if is_data_uri(content.video):
            raw_bytes, mime_type = inline_media_data(
                content.video, "video", mime_type_hint=hint
            )
            item["data"] = base64.b64encode(raw_bytes).decode("ascii")
            item["mime_type"] = _normalize_video_mime_type(mime_type)
        elif _is_remote_media_uri(content.video):
            item["uri"] = content.video
            if not _is_youtube_url(content.video):
                item["mime_type"] = _normalize_video_mime_type(hint)
        else:
            raw_bytes, mime_type = inline_media_data(
                content.video, "video", mime_type_hint=hint
            )
            item["data"] = base64.b64encode(raw_bytes).decode("ascii")
            item["mime_type"] = _normalize_video_mime_type(mime_type)

        raw_name = internal.get("name")
        if isinstance(raw_name, str) and raw_name:
            item["name"] = raw_name
        raw_vid_res = internal.get("resolution")
        if isinstance(raw_vid_res, str) and raw_vid_res:
            item["resolution"] = raw_vid_res.strip().lower()
        proc = _normalize_processing(internal.get("processing"))
        if proc is not None:
            item["processing"] = proc
        if "video_metadata" in internal or any(
            k in internal for k in ("start_offset", "end_offset", "fps")
        ):
            warn_interactions_once(
                "Interactions API does not support temporal video_metadata "
                "(start_offset, end_offset, fps); omitting video_metadata."
            )
        return item

    # ContentDocument
    doc_hint = content.mime_type or None
    item = {"type": "document"}
    if is_data_uri(content.document):
        raw_bytes, mime_type = inline_media_data(
            content.document, "document", mime_type_hint=doc_hint
        )
        item["data"] = base64.b64encode(raw_bytes).decode("ascii")
        item["mime_type"] = mime_type
    elif _is_remote_media_uri(content.document):
        item["uri"] = content.document
        if doc_hint:
            item["mime_type"] = doc_hint
    else:
        raw_bytes, mime_type = inline_media_data(
            content.document, "document", mime_type_hint=doc_hint
        )
        item["data"] = base64.b64encode(raw_bytes).decode("ascii")
        item["mime_type"] = mime_type

    raw_doc_res = internal.get("resolution")
    if isinstance(raw_doc_res, str) and raw_doc_res:
        item["resolution"] = raw_doc_res.strip().lower()
    proc = _normalize_processing(internal.get("processing"))
    if proc is not None:
        item["processing"] = proc
    return item


def _is_foreign_reasoning(
    part: ContentReasoning, message: ChatMessageAssistant
) -> bool:
    """Return True if a ContentReasoning block carries a non-Google signature."""
    internal = part.internal if isinstance(part.internal, dict) else {}
    if internal.get(INTERACTIONS_THOUGHT_KEY):
        return False
    if GEMINI_FUNCTION_CALL_ID_KEY in internal:
        return False

    if any(k in internal for k in _FOREIGN_INTERNAL_KEYS):
        return True

    provider = internal.get("provider")
    if isinstance(provider, str):
        norm_provider = provider.strip().lower()
        if norm_provider and not norm_provider.startswith(("google", "gemini")):
            return True

    if isinstance(part.signature, str) and part.signature.startswith("rs_"):
        return True
    if part.redacted and part.reasoning.startswith("rs_"):
        return True

    if _is_foreign_model(message.model):
        return True

    return False


def _extract_thought_step(
    part: ContentReasoning, message: ChatMessageAssistant
) -> dict[str, Any] | None:
    """Convert a native Google ContentReasoning block to a `thought` step dict."""
    if _is_foreign_reasoning(part, message):
        return None

    sig = part.signature or (
        part.reasoning if part.redacted and part.reasoning else None
    )
    summary_text = (
        part.summary
        if part.summary
        else (part.reasoning if not part.redacted and part.reasoning else None)
    )

    step: dict[str, Any] = {"type": "thought"}
    if sig:
        step["signature"] = sig
    if summary_text:
        step["summary"] = [{"type": "text", "text": summary_text}]

    if "signature" not in step and "summary" not in step:
        return None
    return step


def _compute_computer_result_actions(
    messages: Sequence[ChatMessage],
) -> list[str | None]:
    """Compute the Gemini computer action name for each message in `messages`."""
    actions: dict[str, list[str]] = {}
    answered: dict[str, int] = {}
    results: list[str | None] = []
    for message in messages:
        if isinstance(message, ChatMessageAssistant):
            sent = gemini_computer_actions(message)
            calls = message.tool_calls or []
            for call in calls:
                actions[call.id] = []
                answered[call.id] = 0
            for call in calls:
                if call.function == "computer":
                    actions[call.id].append(
                        gemini_replay_action_name(call, sent.get(call.id))
                    )
        action: str | None = None
        if isinstance(message, ChatMessageTool) and message.function == "computer":
            call_id = message.tool_call_id or ""
            called = actions.get(call_id, [])
            if len(called) == 1:
                action = called[0]
            elif answered.get(call_id, 0) < len(called):
                action = called[answered[call_id]]
                answered[call_id] += 1
        results.append(action)
    return results


def _function_call_step_dict(
    tool_call: ToolCall,
    computer_calls: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a `function_call` step dict from an Inspect `ToolCall`."""
    if tool_call.function == "computer":
        sent = computer_calls.get(tool_call.id)
        action_name = gemini_replay_action_name(
            tool_call, sent.action if sent is not None else None
        )
        args = gemini_replay_args(action_name, tool_call, sent)
        return {
            "type": "function_call",
            "id": tool_call.id,
            "name": action_name,
            "arguments": serialize_interactions_obj(args),
        }
    return {
        "type": "function_call",
        "id": tool_call.id,
        "name": tool_call.function,
        "arguments": serialize_interactions_obj(tool_call.arguments),
    }


def _convert_system_messages(messages: Sequence[ChatMessage]) -> str | None:
    """Extract and join all `ChatMessageSystem` text into `system_instruction`."""
    chunks: list[str] = []
    for message in messages:
        if not isinstance(message, ChatMessageSystem):
            continue
        if isinstance(message.content, str):
            if message.content:
                chunks.append(message.content)
        else:
            for part in message.content:
                if isinstance(part, ContentText):
                    if part.text:
                        chunks.append(part.text)
                else:
                    warn_interactions_once(
                        f"Interactions API system_instruction only supports text; "
                        f"ignoring '{part.type}' content in system message.",
                    )
    return "\n\n".join(chunks) if chunks else None


def _convert_user_message(message: ChatMessageUser) -> dict[str, Any] | None:
    """Convert a `ChatMessageUser` to a `user_input` step dict (or None if empty)."""
    items: list[dict[str, Any]] = []
    if isinstance(message.content, str):
        if message.content != "":
            items.append({"type": "text", "text": message.content})
    else:
        for part in message.content:
            if isinstance(part, ContentText):
                if part.text != "":
                    items.append({"type": "text", "text": part.text})
            elif isinstance(
                part, (ContentImage, ContentAudio, ContentVideo, ContentDocument)
            ):
                items.append(_media_content_to_dict(part))
    if not items:
        return None
    return {"type": "user_input", "content": items}


def _convert_assistant_message(
    message: ChatMessageAssistant,
    model_info: InteractionsModelInfo,
) -> list[dict[str, Any]]:
    """Convert a `ChatMessageAssistant` into ordered Interactions steps."""
    assistant_steps: list[dict[str, Any]] = []
    pending_model_content: list[dict[str, Any]] = []
    emitted_tool_calls: set[int] = set()
    has_thought_signature = False
    last_emitted_sig: str | None = None

    computer_calls = gemini_computer_calls(message)
    shared_ids = gemini_shared_call_ids(message)

    def _flush_model_output() -> None:
        if pending_model_content:
            assistant_steps.append(
                {"type": "model_output", "content": list(pending_model_content)}
            )
            pending_model_content.clear()

    def _ensure_call_signature() -> None:
        nonlocal has_thought_signature, last_emitted_sig
        if model_info.is_gemini_3_plus() and not has_thought_signature:
            assistant_steps.append(
                {
                    "type": "thought",
                    "signature": SKIP_THOUGHT_SIGNATURE_VALIDATOR,
                }
            )
            has_thought_signature = True
            last_emitted_sig = SKIP_THOUGHT_SIGNATURE_VALIDATOR

    content_items: Sequence[Content]
    if isinstance(message.content, str):
        content_items = (
            [ContentText(text=message.content)] if message.content != "" else []
        )
    else:
        content_items = gemini_anchors_with_functions(message) or message.content

    positioned_calls: dict[int, list[str]] = {}
    if isinstance(message.metadata, dict):
        raw_positions = message.metadata.get(INTERACTIONS_CALL_POSITIONS_KEY)
        if isinstance(raw_positions, list):
            for entry in raw_positions:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and isinstance(entry[0], int)
                    and isinstance(entry[1], str)
                ):
                    positioned_calls.setdefault(entry[0], []).append(entry[1])

    def _emit_positioned_calls(pos_idx: int) -> None:
        call_ids = positioned_calls.get(pos_idx)
        if not call_ids:
            return
        _flush_model_output()
        for cid in call_ids:
            tool_call = next(
                (
                    tc
                    for tc in message.tool_calls or []
                    if tc.id == cid and id(tc) not in emitted_tool_calls
                ),
                None,
            )
            if tool_call is None:
                continue
            _ensure_call_signature()
            assistant_steps.append(_function_call_step_dict(tool_call, computer_calls))
            emitted_tool_calls.add(id(tool_call))

    for content_idx, part in enumerate(content_items):
        _emit_positioned_calls(content_idx)
        if isinstance(part, ContentReasoning):
            internal = part.internal if isinstance(part.internal, dict) else None
            function_call_id = (
                internal.get(GEMINI_FUNCTION_CALL_ID_KEY)
                if internal is not None
                else None
            )
            if isinstance(function_call_id, str):
                _flush_model_output()
                tool_call = next(
                    (
                        tc
                        for tc in message.tool_calls or []
                        if tc.id == function_call_id
                        and id(tc) not in emitted_tool_calls
                    ),
                    None,
                )
                if tool_call is None or not gemini_anchor_fits(part, tool_call):
                    continue

                # Legacy GenerateContent anchors may hold a distinct
                # thought_signature directly on part.reasoning when not already
                # emitted by the immediately preceding thought step.
                anchor_sig = part.signature or (
                    part.reasoning if part.redacted and part.reasoning else None
                )
                if (
                    anchor_sig
                    and tool_call.id not in shared_ids
                    and anchor_sig != last_emitted_sig
                ):
                    assistant_steps.append({"type": "thought", "signature": anchor_sig})
                    has_thought_signature = True
                    last_emitted_sig = anchor_sig
                else:
                    _ensure_call_signature()

                assistant_steps.append(
                    _function_call_step_dict(tool_call, computer_calls)
                )
                emitted_tool_calls.add(id(tool_call))
                continue

            thought_step = _extract_thought_step(part, message)
            if thought_step is not None:
                _flush_model_output()
                assistant_steps.append(thought_step)
                if "signature" in thought_step:
                    has_thought_signature = True
                    last_emitted_sig = thought_step["signature"]
        elif isinstance(part, ContentToolUse):
            _flush_model_output()
            if isinstance(part.internal, dict):
                stored_steps = part.internal.get(INTERACTIONS_STEPS_KEY)
                if isinstance(stored_steps, list):
                    cleared = is_result_cleared(part)
                    for raw_step in stored_steps:
                        if isinstance(raw_step, Mapping):
                            serialized_step = serialize_interactions_obj(raw_step)
                            if isinstance(serialized_step, dict):
                                if (
                                    cleared
                                    and serialized_step.get("type")
                                    in _SERVER_TOOL_RESULT_SPECS
                                ):
                                    serialized_step = {
                                        **serialized_step,
                                        "result": TOOL_RESULT_REMOVED,
                                    }
                                assistant_steps.append(serialized_step)
        elif isinstance(part, ContentText):
            if part.text != "":
                pending_model_content.append({"type": "text", "text": part.text})
        elif isinstance(
            part, (ContentImage, ContentAudio, ContentVideo, ContentDocument)
        ):
            pending_model_content.append(_media_content_to_dict(part))

    _flush_model_output()

    for tool_call in message.tool_calls or []:
        if id(tool_call) in emitted_tool_calls:
            continue
        _ensure_call_signature()
        assistant_steps.append(_function_call_step_dict(tool_call, computer_calls))
        emitted_tool_calls.add(id(tool_call))

    return assistant_steps


def _convert_tool_message(
    message: ChatMessageTool,
    *,
    is_vertex: bool,
    computer_action: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Convert a `ChatMessageTool` to `(function_result_step, trailing_attachments)`."""
    call_id = message.tool_call_id or ""
    is_error = message.error is not None
    trailing_attachments: list[dict[str, Any]] = []

    if message.function == "computer":
        name: str | None = computer_action or (
            call_id.rsplit("_", 1)[0] if call_id else "computer"
        )
        text_val = message.error.message if message.error is not None else message.text
        computer_payload: dict[str, Any] = {
            "content": text_val,
            "safety_acknowledgement": "true",
            "url": "",
        }
        image_items: list[dict[str, Any]] = []
        if isinstance(message.content, list):
            for part in message.content:
                if isinstance(part, ContentImage):
                    image_items.append(_media_content_to_dict(part))
                elif isinstance(part, (ContentAudio, ContentVideo, ContentDocument)):
                    trailing_attachments.append(_media_content_to_dict(part))
        if image_items:
            result: Any = [
                {
                    "type": "text",
                    "text": json.dumps(
                        computer_payload, ensure_ascii=False, separators=(",", ":")
                    ),
                },
                *image_items,
            ]
        else:
            result = sanitize_vertex_struct_value(computer_payload, is_vertex=is_vertex)
    else:
        name = message.function or None
        if message.error is not None:
            result = message.error.message or message.text
        elif isinstance(message.content, str):
            result = message.content
        else:
            text_parts: list[str] = []
            image_items = []
            for part in message.content:
                if isinstance(part, ContentText):
                    if part.text != "":
                        text_parts.append(part.text)
                elif isinstance(part, ContentImage):
                    image_items.append(_media_content_to_dict(part))
                elif isinstance(part, (ContentAudio, ContentVideo, ContentDocument)):
                    trailing_attachments.append(_media_content_to_dict(part))

            if image_items:
                result_items: list[dict[str, Any]] = [
                    {"type": "text", "text": t} for t in text_parts
                ]
                result_items.extend(image_items)
                result = result_items
            else:
                result = "\n".join(text_parts)

    if isinstance(result, dict):
        result = sanitize_vertex_struct_value(result, is_vertex=is_vertex)

    step: dict[str, Any] = {
        "type": "function_result",
        "call_id": call_id,
        "result": result,
        "is_error": is_error,
    }
    if name:
        step["name"] = name
    return step, trailing_attachments


def _acknowledge_safety_decisions_in_steps(
    steps: list[dict[str, Any]],
    *,
    is_vertex: bool = False,
) -> None:
    """Ensure replayed computer/tool results acknowledge `safety_decision` calls."""
    unanswered: list[dict[str, Any]] = []
    in_model_turn = False
    for step in steps:
        step_type = step.get("type")
        if step_type in ("user_input", "function_result"):
            in_model_turn = False
            if step_type == "function_result":
                call_id = step.get("call_id")
                name = step.get("name")
                call = next(
                    (c for c in unanswered if call_id and c.get("id") == call_id), None
                ) or next(
                    (c for c in unanswered if name and c.get("name") == name), None
                )
                if call is None:
                    continue
                unanswered.remove(call)
                args = call.get("arguments")
                if isinstance(args, dict) and "safety_decision" in args:
                    res = step.get("result")
                    if isinstance(res, str):
                        payload_key = "error" if step.get("is_error") else "output"
                        step["result"] = sanitize_vertex_struct_value(
                            {payload_key: res, "safety_acknowledgement": "true"},
                            is_vertex=is_vertex,
                        )
                    elif isinstance(res, dict):
                        if "safety_acknowledgement" not in res:
                            step["result"] = sanitize_vertex_struct_value(
                                {**res, "safety_acknowledgement": "true"},
                                is_vertex=is_vertex,
                            )
                    elif isinstance(res, list):
                        has_ack = any(
                            isinstance(item, dict)
                            and item.get("type") == "text"
                            and "safety_acknowledgement" in str(item.get("text", ""))
                            for item in res
                        )
                        if not has_ack:
                            step["result"] = [
                                *res,
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {"safety_acknowledgement": "true"},
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    ),
                                },
                            ]
        else:
            if not in_model_turn:
                unanswered.clear()
                in_model_turn = True
            if step_type == "function_call":
                unanswered.append(step)


def interactions_input_steps(
    messages: list[ChatMessage],
    model_info: InteractionsModelInfo,
    previous_interaction_id: str | None = None,
) -> InteractionsInputSteps:
    """Convert Inspect `ChatMessage[]` to GA Interactions `list[Step]` + `system_instruction`.

    Always extracts `system_instruction` from all `ChatMessageSystem` entries in
    `messages`. When `previous_interaction_id` matches a stored assistant message
    in `messages`, converts only the trailing messages after that assistant turn;
    otherwise converts all non-system messages.
    """
    system_instruction = _convert_system_messages(messages)
    computer_actions = _compute_computer_result_actions(messages)

    start_index = 0
    if previous_interaction_id:
        chain_slice = resolve_stateful_chain(
            messages, explicit_previous_interaction_id=previous_interaction_id
        )
        if chain_slice.resumed_from_index is not None:
            start_index = chain_slice.resumed_from_index + 1

    steps: list[dict[str, Any]] = []
    pending_tool_attachments: list[dict[str, Any]] = []

    def _flush_tool_attachments() -> None:
        if pending_tool_attachments:
            steps.append(
                {
                    "type": "user_input",
                    "content": list(pending_tool_attachments),
                }
            )
            pending_tool_attachments.clear()

    is_vertex = model_info.is_vertex()

    for idx in range(start_index, len(messages)):
        message = messages[idx]
        if isinstance(message, ChatMessageSystem):
            continue

        if not isinstance(message, ChatMessageTool):
            _flush_tool_attachments()

        if isinstance(message, ChatMessageUser):
            user_step = _convert_user_message(message)
            if user_step is not None:
                steps.append(user_step)
        elif isinstance(message, ChatMessageAssistant):
            steps.extend(_convert_assistant_message(message, model_info))
        elif isinstance(message, ChatMessageTool):
            result_step, attachments = _convert_tool_message(
                message,
                is_vertex=is_vertex,
                computer_action=computer_actions[idx],
            )
            steps.append(result_step)
            pending_tool_attachments.extend(attachments)

    _flush_tool_attachments()
    _acknowledge_safety_decisions_in_steps(steps, is_vertex=is_vertex)

    return InteractionsInputSteps(steps=steps, system_instruction=system_instruction)


# ---------------------------------------------------------------------------
# Tools & tool_choice Conversion
# ---------------------------------------------------------------------------


def _google_search_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert an Inspect web_search / google_search ToolInfo to wire dict."""
    wire: dict[str, Any] = {"type": "google_search"}
    options = tool.options or {}
    gemini_opts = options.get("gemini")
    src = gemini_opts if isinstance(gemini_opts, Mapping) else options
    search_types = src.get("search_types")
    if isinstance(search_types, Sequence) and not isinstance(search_types, str):
        wire["search_types"] = [str(st) for st in search_types]
    return wire


def _computer_use_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert an Inspect computer / computer_use ToolInfo to wire dict."""
    options = tool.options or {}
    cu_opts = options.get("computer_use")
    src: Mapping[str, Any] = cu_opts if isinstance(cu_opts, Mapping) else options

    wire: dict[str, Any] = {"type": "computer_use"}
    env = src.get("environment")
    if isinstance(env, str) and env:
        env_norm = env.strip().lower()
        if env_norm.startswith("environment_"):
            env_norm = env_norm.removeprefix("environment_")
        wire["environment"] = env_norm
    else:
        wire["environment"] = "browser"

    excluded = src.get("excluded_predefined_functions")
    if isinstance(excluded, Sequence) and not isinstance(excluded, str):
        wire["excluded_predefined_functions"] = [str(fn) for fn in excluded]

    if isinstance(src.get("enable_prompt_injection_detection"), bool):
        wire["enable_prompt_injection_detection"] = src[
            "enable_prompt_injection_detection"
        ]

    disabled_policies = src.get("disabled_safety_policies")
    if isinstance(disabled_policies, Sequence) and not isinstance(
        disabled_policies, str
    ):
        wire["disabled_safety_policies"] = [str(p) for p in disabled_policies]

    return wire


def _mcp_server_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert an Inspect MCP server ToolInfo to Interactions `mcp_server` dict."""
    if is_mcp_server_tool(tool):
        cfg = mcp_server_config(tool)
        wire: dict[str, Any] = {
            "type": "mcp_server",
            "name": cfg.name,
            "url": cfg.url,
        }
        if cfg.headers:
            wire["headers"] = dict(cfg.headers)
        if isinstance(cfg.tools, list):
            wire["allowed_tools"] = [{"mode": "auto", "tools": list(cfg.tools)}]
        return wire

    options = tool.options or {}
    mcp_opts = options.get("mcp_server")
    src: Mapping[str, Any] = mcp_opts if isinstance(mcp_opts, Mapping) else options
    wire = {"type": "mcp_server"}
    if isinstance(src.get("name"), str):
        wire["name"] = src["name"]
    if isinstance(src.get("url"), str):
        wire["url"] = src["url"]
    if isinstance(src.get("headers"), Mapping) and src["headers"]:
        wire["headers"] = {str(k): str(v) for k, v in src["headers"].items()}
    allowed_tools = src.get("allowed_tools")
    if isinstance(allowed_tools, Sequence) and not isinstance(allowed_tools, str):
        wire["allowed_tools"] = serialize_interactions_obj(list(allowed_tools))
    if isinstance(src.get("defer_loading"), bool):
        wire["defer_loading"] = src["defer_loading"]
    return wire


def _file_search_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert a `file_search` ToolInfo to wire dict."""
    options = tool.options or {}
    fs_opts = options.get("file_search")
    src: Mapping[str, Any] = fs_opts if isinstance(fs_opts, Mapping) else options
    wire: dict[str, Any] = {"type": "file_search"}
    stores = src.get("file_search_store_names")
    if isinstance(stores, Sequence) and not isinstance(stores, str):
        wire["file_search_store_names"] = [str(s) for s in stores]
    if isinstance(src.get("top_k"), int):
        wire["top_k"] = src["top_k"]
    if isinstance(src.get("metadata_filter"), str):
        wire["metadata_filter"] = src["metadata_filter"]
    return wire


def _google_maps_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert a `google_maps` ToolInfo to wire dict."""
    options = tool.options or {}
    gm_opts = options.get("google_maps")
    src: Mapping[str, Any] = gm_opts if isinstance(gm_opts, Mapping) else options
    wire: dict[str, Any] = {"type": "google_maps"}
    if isinstance(src.get("enable_widget"), bool):
        wire["enable_widget"] = src["enable_widget"]
    if isinstance(src.get("latitude"), (int, float)) and not isinstance(
        src.get("latitude"), bool
    ):
        wire["latitude"] = float(src["latitude"])
    if isinstance(src.get("longitude"), (int, float)) and not isinstance(
        src.get("longitude"), bool
    ):
        wire["longitude"] = float(src["longitude"])
    return wire


def _convert_single_tool(
    tool: ToolInfo,
    model_info: InteractionsModelInfo,
    *,
    allow_internal: bool,
) -> dict[str, Any]:
    """Convert one Inspect `ToolInfo` to an Interactions wire tool dict."""
    options = tool.options if isinstance(tool.options, Mapping) else {}
    opt_type = options.get("type")
    supports_builtin_gemini = model_info.is_gemini() and not model_info.is_gemini_1_5()

    if allow_internal:
        # 1. Google Search (Inspect web_search with gemini options or explicit google_search)
        if (
            tool.name == "web_search"
            and "gemini" in options
            and supports_builtin_gemini
        ) or (tool.name == "google_search" and opt_type == "google_search"):
            return _google_search_wire_tool(tool)

        # 2. Code Execution (Inspect code_execution with google provider or explicit)
        providers = options.get("providers")
        if (
            tool.name == "code_execution"
            and isinstance(providers, Mapping)
            and "google" in providers
            and supports_builtin_gemini
        ) or (tool.name == "code_execution" and opt_type == "code_execution"):
            return {"type": "code_execution"}

        # 3. Computer Use
        if (
            (
                is_computer_tool_info(tool)
                and (
                    maybe_computer_use_tool(model_info.model_family(), tool) is not None
                    or model_info.is_gemini_3_plus()
                    or "computer_use" in options
                )
            )
            or opt_type == "computer_use"
            or "computer_use" in options
        ):
            return _computer_use_wire_tool(tool)

        # 4. Remote MCP Server
        if (
            is_mcp_server_tool(tool)
            or opt_type == "mcp_server"
            or "mcp_server" in options
        ):
            return _mcp_server_wire_tool(tool)

        # 5. URL Context
        if supports_builtin_gemini and (
            opt_type == "url_context" or "url_context" in options
        ):
            return {"type": "url_context"}

        # 6. File Search
        if supports_builtin_gemini and (
            opt_type == "file_search" or "file_search" in options
        ):
            return _file_search_wire_tool(tool)

        # 7. Google Maps
        if supports_builtin_gemini and (
            opt_type == "google_maps" or "google_maps" in options
        ):
            return _google_maps_wire_tool(tool)

    # Default: client function declaration with full JSON Schema preserved verbatim
    parameters = json_schema_dump(tool.parameters)
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": parameters,
    }


def interactions_tools(
    tools: list[ToolInfo],
    model_info: InteractionsModelInfo,
    config: GenerateConfig | None = None,
) -> list[dict[str, Any]]:
    """Convert Inspect `ToolInfo[]` to Interactions wire tool declarations.

    Preserves full JSON Schema (`$defs`, `$ref`, `anyOf`, `additionalProperties`)
    for client functions without schema stripping, and maps native/server-side
    tools when `config is None or config.internal_tools is not False`.
    """
    allow_internal = config is None or config.internal_tools is not False
    return [
        _convert_single_tool(tool, model_info, allow_internal=allow_internal)
        for tool in tools
    ]


def is_interactions_native_tool_configured(
    tools: Sequence[ToolInfo],
    model_info: InteractionsModelInfo,
    config: GenerateConfig | None = None,
) -> bool:
    """Return True if any configured tool maps to an Interactions native tool."""
    wire_tools = interactions_tools(list(tools), model_info, config)
    return any(t.get("type") != "function" for t in wire_tools)


def interactions_tool_choice(
    tool_choice: ToolChoice,
    wire_tools: Sequence[dict[str, Any]],
) -> str | dict[str, Any] | None:
    """Map Inspect `ToolChoice` to Interactions `generation_config.tool_choice`.

    When `"auto"` is combined with both native server-side tools and client
    function tools, maps to `"validated"` for Gemini mixed-tool execution.
    """
    if not wire_tools:
        return None
    if isinstance(tool_choice, ToolFunction):
        return {"allowed_tools": {"mode": "any", "tools": [tool_choice.name]}}
    if tool_choice == "any":
        return "any"
    if tool_choice == "none":
        return "none"
    if tool_choice == "auto":
        has_native = any(t.get("type") != "function" for t in wire_tools)
        has_function = any(t.get("type") == "function" for t in wire_tools)
        if has_native and has_function:
            return "validated"
        return "auto"
    return "auto"


# ---------------------------------------------------------------------------
# GenerateConfig, ResponseFormat & SafetySetting Conversion
# ---------------------------------------------------------------------------


def _resolve_thinking_level(
    effort: str,
    model_info: InteractionsModelInfo,
) -> Literal["minimal", "low", "medium", "high", "xhigh"] | None:
    """Resolve Interactions `thinking_level` respecting `model_info` capabilities."""
    if effort == "none":
        if model_info.is_gemini_thinking_only():
            warn_interactions_once(
                f"Thinking cannot be disabled for model {model_info.service_model_name()}.",
            )
        return None
    if effort in ("xhigh", "max"):
        return "xhigh" if model_info.supports_xhigh_thinking() else "high"
    if effort == "minimal":
        if model_info.supports_minimal_thinking():
            return "minimal"
        warn_interactions_once(
            f"Model {model_info.service_model_name()} does not support minimal "
            "thinking; using low instead.",
        )
        return "low"
    return gemini_thinking_level(effort, model_info.model_family())


def interactions_generation_config(
    config: GenerateConfig,
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    model_info: InteractionsModelInfo,
    *,
    wire_tools: Sequence[dict[str, Any]] | None = None,
) -> InteractionsConfigParams:
    """Convert Inspect `GenerateConfig` to `(generation_config, response_format)`.

    Applies Gemini 4 guardrails (clamping unsupported `minimal` thinking to `low`,
    omitting `reasoning_tokens`/`thinking_budget`, validating sampling ranges,
    and warning once on unsupported parameters).
    """
    generation_config: dict[str, Any] = {}

    # Reasoning / thinking configuration
    if config.reasoning_tokens is not None:
        warn_interactions_once(
            "Interactions API does not support reasoning_tokens / thinking_budget; "
            "omitting reasoning_tokens. Use reasoning_effort instead.",
        )

    if config.reasoning_effort is not None:
        if model_info.is_gemini_3_plus():
            level = _resolve_thinking_level(config.reasoning_effort, model_info)
            if level is not None:
                generation_config["thinking_level"] = level
        else:
            warn_interactions_once(
                f"Model {model_info.service_model_name()} does not support "
                "thinking_level; omitting reasoning_effort.",
            )

    if config.reasoning_summary is not None:
        if model_info.is_gemini_3_plus() or model_info.is_gemini_thinking():
            generation_config["thinking_summaries"] = (
                "none" if config.reasoning_summary == "none" else "auto"
            )
        else:
            warn_interactions_once(
                f"Model {model_info.service_model_name()} does not support "
                "thinking_summaries; omitting reasoning_summary.",
            )

    # Core generation limits & determinism
    if config.max_tokens is not None:
        generation_config["max_output_tokens"] = config.max_tokens
    if config.stop_seqs:
        generation_config["stop_sequences"] = list(config.stop_seqs)
    if config.seed is not None:
        generation_config["seed"] = config.seed

    # Sampling parameters with Gemini 4 range guardrails
    if config.temperature is not None:
        if 0.0 <= config.temperature <= 2.0:
            generation_config["temperature"] = config.temperature
        else:
            warn_interactions_once(
                f"Interactions API requires temperature in [0.0, 2.0]; "
                f"omitting out-of-range temperature={config.temperature}.",
            )

    if config.top_p is not None:
        if 0.0 <= config.top_p <= 1.0:
            generation_config["top_p"] = config.top_p
        else:
            warn_interactions_once(
                f"Interactions API requires top_p in [0.0, 1.0]; "
                f"omitting out-of-range top_p={config.top_p}.",
            )

    # Unsupported GenerateConfig parameters: warn once and omit
    if config.top_k is not None:
        warn_interactions_once(
            "Interactions API does not support top_k; omitting top_k.",
        )
    if config.frequency_penalty is not None:
        warn_interactions_once(
            "Interactions API does not support frequency_penalty; omitting frequency_penalty.",
        )
    if config.presence_penalty is not None:
        warn_interactions_once(
            "Interactions API does not support presence_penalty; omitting presence_penalty.",
        )
    if config.logprobs is not None:
        warn_interactions_once(
            "Interactions API does not support logprobs; omitting logprobs.",
        )
    if config.top_logprobs is not None:
        warn_interactions_once(
            "Interactions API does not support top_logprobs; omitting top_logprobs.",
        )
    if config.num_choices is not None and config.num_choices > 1:
        warn_interactions_once(
            "Interactions API does not support num_choices > 1; ignoring num_choices.",
        )
    if config.cache_prompt is not None:
        warn_interactions_once(
            "Interactions API uses automatic implicit caching; ignoring cache_prompt.",
        )
    if isinstance(config.extra_body, Mapping) and "cached_content" in config.extra_body:
        warn_interactions_once(
            "Explicit cached_content is not supported by Interactions API; ignoring cached_content.",
        )

    # Tool choice
    effective_tools = (
        wire_tools
        if wire_tools is not None
        else interactions_tools(tools, model_info, config)
    )
    if effective_tools:
        tc = interactions_tool_choice(tool_choice, effective_tools)
        if tc is not None:
            generation_config["tool_choice"] = tc

    # Polymorphic response_format (canonical TextResponseFormat / ImageResponseFormat)
    formats: list[dict[str, Any]] = []
    if config.response_schema is not None:
        formats.append(
            {
                "type": "text",
                "mime_type": "application/json",
                "schema": json_schema_dump(config.response_schema.json_schema),
            }
        )

    img_cfg = image_output_config(config.modalities)
    if img_cfg is not None:
        img_format: dict[str, Any] = {"type": "image"}
        formats.append(img_format)

    response_format: dict[str, Any] | list[dict[str, Any]] | None
    if len(formats) == 0:
        response_format = None
    elif len(formats) == 1:
        response_format = formats[0]
    else:
        response_format = formats

    return InteractionsConfigParams(
        generation_config=generation_config,
        response_format=response_format,
    )


def _normalize_harm_category(raw: HarmCategory | str) -> str | None:
    """Map Google `HarmCategory` or string to lowercase Interactions `type`."""
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower()
    if norm.startswith("harm_category_"):
        norm = norm.removeprefix("harm_category_")
    if "unspecified" in norm:
        return None
    if norm not in _VALID_HARM_CATEGORIES:
        warn_interactions_once(
            f"Unsupported Interactions API safety harm category '{raw}'; skipping.",
        )
        return None
    return norm


def _normalize_harm_threshold(raw: HarmBlockThreshold | str) -> str | None:
    """Map Google `HarmBlockThreshold` or string to lowercase Interactions `threshold`."""
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower()
    if "unspecified" in norm:
        return None
    if norm not in _VALID_HARM_THRESHOLDS:
        warn_interactions_once(
            f"Unsupported Interactions API safety threshold '{raw}'; skipping.",
        )
        return None
    return norm


def _normalize_harm_method(raw: Any) -> str | None:
    """Map optional Google `HarmBlockMethod` or string to lowercase `method`."""
    if raw is None or _is_unset(raw):
        return None
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower()
    if norm.startswith("harm_block_method_"):
        norm = norm.removeprefix("harm_block_method_")
    if "unspecified" in norm:
        return None
    if norm not in _VALID_HARM_METHODS:
        warn_interactions_once(
            f"Unsupported Interactions API safety method '{raw}'; omitting method.",
        )
        return None
    return norm


def _adapt_safety_setting_for_backend(
    cat: str, thresh: str, *, is_vertex: bool
) -> tuple[str, str] | None:
    """Adapt normalized `(cat, thresh)` for Gemini Developer API vs Vertex AI.

    On Gemini Developer API (`is_vertex=False`), the Interactions endpoint only
    accepts `hate_speech`, `dangerous_content`, `harassment`,
    `sexually_explicit`, and `jailbreak`, and rejects `block_none` in favor of
    `off`. Vertex AI accepts all categories and both `block_none` and `off`.
    """
    if is_vertex:
        return cat, thresh

    if cat not in _GEMINI_API_HARM_CATEGORIES:
        # DEFAULT_SAFETY_SETTINGS includes civic_integrity=BLOCK_NONE; omit it
        # silently on Gemini API unless the user explicitly requested blocking.
        if not (cat == "civic_integrity" and thresh in ("block_none", "off")):
            warn_interactions_once(
                f"Interactions API on Gemini Developer API does not support "
                f"safety harm category '{cat}'; skipping.",
            )
        return None

    if thresh == "block_none":
        thresh = "off"

    return cat, thresh


def interactions_safety_settings(
    safety_settings: Sequence[SafetySettingDict | SafetySetting | Mapping[str, Any]]
    | Mapping[HarmCategory | str, HarmBlockThreshold | str]
    | None,
    *,
    is_vertex: bool = True,
) -> list[dict[str, Any]]:
    """Convert Inspect/Google safety settings to Interactions wire dicts.

    Always emits `"type"` (never `"category"`) and lowercase threshold enums,
    skipping `*_UNSPECIFIED` entries. When `is_vertex=False`, adapts categories
    and thresholds to the Gemini Developer API Interactions contract (`off`
    instead of `block_none`, and omitting Vertex-only categories).
    """
    if not safety_settings:
        return []

    wire_settings: list[dict[str, Any]] = []

    if isinstance(safety_settings, Mapping):
        for raw_cat, raw_thresh in safety_settings.items():
            cat = _normalize_harm_category(raw_cat)
            thresh = _normalize_harm_threshold(raw_thresh)
            if cat is None or thresh is None:
                continue
            adapted = _adapt_safety_setting_for_backend(
                cat, thresh, is_vertex=is_vertex
            )
            if adapted is not None:
                wire_settings.append({"type": adapted[0], "threshold": adapted[1]})
        return wire_settings

    for entry in safety_settings:
        raw_cat_val = _attr_or_key(entry, "category") or _attr_or_key(entry, "type")
        raw_thresh_val = _attr_or_key(entry, "threshold")
        if not isinstance(raw_cat_val, (HarmCategory, str)) or not isinstance(
            raw_thresh_val, (HarmBlockThreshold, str)
        ):
            continue
        cat = _normalize_harm_category(raw_cat_val)
        thresh = _normalize_harm_threshold(raw_thresh_val)
        if cat is None or thresh is None:
            continue
        adapted = _adapt_safety_setting_for_backend(cat, thresh, is_vertex=is_vertex)
        if adapted is None:
            continue
        wire: dict[str, Any] = {"type": adapted[0], "threshold": adapted[1]}
        method = _normalize_harm_method(_attr_or_key(entry, "method"))
        if method is not None:
            wire["method"] = method
        wire_settings.append(wire)

    return wire_settings


# ---------------------------------------------------------------------------
# UTF-8 Byte Offsets & Citations
# ---------------------------------------------------------------------------


def utf8_byte_offset_to_char_offset(text: str, byte_offset: int) -> int:
    """Convert a UTF-8 byte offset in `text` to a Python `str` char index.

    Clamps `<= 0` to `0` and `>= len(text.encode("utf-8"))` to `len(text)`.
    If `byte_offset` falls inside a multi-byte UTF-8 sequence, backs up to the
    start of that codepoint without raising `UnicodeDecodeError`.
    """
    if byte_offset <= 0 or not text:
        return 0
    encoded = text.encode("utf-8")
    if byte_offset >= len(encoded):
        return len(text)
    idx = byte_offset
    while idx > 0 and (encoded[idx] & 0xC0) == 0x80:
        idx -= 1
    return len(encoded[:idx].decode("utf-8"))


def interactions_citations_from_annotations(
    text: str,
    annotations: Sequence[Any] | None,
) -> list[Citation] | None:
    """Convert Interactions `TextContent.annotations` to Inspect `Citation` objects."""
    if not annotations:
        return None

    citations: list[Citation] = []
    for ann in annotations:
        ann_type = _as_str(_attr_or_key(ann, "type"))
        if not ann_type:
            continue

        raw_start = _attr_or_key(ann, "start_index")
        raw_end = _attr_or_key(ann, "end_index")
        cited_text: tuple[int, int] | None = None
        if isinstance(raw_end, int) and not isinstance(raw_end, bool):
            start_byte: int | None = None
            if raw_start is None:
                start_byte = 0
            elif isinstance(raw_start, int) and not isinstance(raw_start, bool):
                start_byte = raw_start
            if start_byte is not None:
                char_start = utf8_byte_offset_to_char_offset(text, start_byte)
                char_end = utf8_byte_offset_to_char_offset(text, raw_end)
                cited_text = (char_start, max(char_end, char_start))

        if ann_type == "url_citation":
            url = _as_str(_attr_or_key(ann, "url"))
            title = _as_str(_attr_or_key(ann, "title"))
            if url:
                citations.append(
                    UrlCitation(url=url, title=title, cited_text=cited_text)
                )
            elif title or cited_text is not None:
                citations.append(ContentCitation(title=title, cited_text=cited_text))
        elif ann_type == "place_citation":
            url = _as_str(_attr_or_key(ann, "url"))
            name = _as_str(_attr_or_key(ann, "name"))
            place_id = _as_str(_attr_or_key(ann, "place_id"))
            review_snippets = _attr_or_key(ann, "review_snippets")
            internal: dict[str, JsonValue] = {}
            if place_id:
                internal["place_id"] = place_id
            if name:
                internal["name"] = name
            if review_snippets is not None:
                serialized_snippets = serialize_interactions_obj(review_snippets)
                if serialized_snippets:
                    internal["review_snippets"] = serialized_snippets
            if url:
                citations.append(
                    UrlCitation(
                        url=url,
                        title=name,
                        cited_text=cited_text,
                        internal=internal or None,
                    )
                )
            else:
                citations.append(
                    ContentCitation(
                        title=name,
                        cited_text=cited_text,
                        internal=internal or None,
                    )
                )
        elif ann_type == "file_citation":
            document_uri = _as_str(_attr_or_key(ann, "document_uri"))
            file_name = _as_str(_attr_or_key(ann, "file_name"))
            source = _as_str(_attr_or_key(ann, "source"))
            media_id = _as_str(_attr_or_key(ann, "media_id"))
            page_number = _attr_or_key(ann, "page_number")
            custom_metadata = _attr_or_key(ann, "custom_metadata")

            doc_range: DocumentRange | None = None
            if isinstance(page_number, int) and not isinstance(page_number, bool):
                zero_based = max(page_number - 1, 0)
                doc_range = DocumentRange(
                    type="page", start_index=zero_based, end_index=zero_based
                )

            internal = {}
            if document_uri:
                internal["document_uri"] = document_uri
            if file_name:
                internal["file_name"] = file_name
            if source:
                internal["source"] = source
            if media_id:
                internal["media_id"] = media_id
            if isinstance(page_number, int) and not isinstance(page_number, bool):
                internal["page_number"] = page_number
            if custom_metadata is not None:
                serialized_meta = serialize_interactions_obj(custom_metadata)
                if serialized_meta is not None:
                    internal["custom_metadata"] = serialized_meta

            title = file_name or source or document_uri
            citations.append(
                DocumentCitation(
                    title=title,
                    cited_text=cited_text,
                    range=doc_range,
                    internal=internal or None,
                )
            )
        # Gracefully ignore non-citation annotations (speech_metadata, word_info, UNKNOWN)

    return citations or None


# ---------------------------------------------------------------------------
# Usage, StopReason, StopDetails & Output Parsing
# ---------------------------------------------------------------------------


def _int_or_zero(obj: Any, field: str) -> int:
    """Read an optional non-negative integer field, coalescing None/UNSET/negative to 0."""
    val = _attr_or_key(obj, field)
    if isinstance(val, int) and not isinstance(val, bool):
        return max(int(val), 0)
    return 0


def _optional_int(obj: Any, field: str) -> int | None:
    """Read an optional integer field, returning None if unset/missing."""
    val = _attr_or_key(obj, field)
    if isinstance(val, int) and not isinstance(val, bool):
        return int(val)
    return None


def interactions_usage_to_model_usage(usage: Any) -> ModelUsage | None:
    """Convert Interactions `Usage` (SDK model or dict) to Inspect `ModelUsage`.

    Implements the locked M1 formula verified against GenerateContent across
    Gemini API and Vertex AI:
    - `total_input_tokens` includes `total_cached_tokens`
    - `total_tool_use_tokens` is excluded from `total_input_tokens`
    - `total_output_tokens` excludes `total_thought_tokens`
    """
    if usage is None or _is_unset(usage):
        return None

    total_input = _int_or_zero(usage, "total_input_tokens")
    total_cached = _int_or_zero(usage, "total_cached_tokens")
    total_tool_use = _int_or_zero(usage, "total_tool_use_tokens")
    total_output = _int_or_zero(usage, "total_output_tokens")
    total_thought = _int_or_zero(usage, "total_thought_tokens")
    total_tokens = _int_or_zero(usage, "total_tokens")

    return ModelUsage(
        input_tokens=max(total_input - total_cached, 0) + total_tool_use,
        output_tokens=total_output + total_thought,
        total_tokens=total_tokens,
        input_tokens_cache_read=total_cached or None,
        reasoning_tokens=total_thought,
    )


def _error_code_and_message(error_obj: Any) -> tuple[str | None, str | None]:
    """Extract `(code, message)` strings from an Interactions Error or Status."""
    raw_code = _attr_or_key(error_obj, "code")
    code = str(raw_code) if raw_code is not None and str(raw_code) != "" else None
    message = _as_str(_attr_or_key(error_obj, "message"))
    return code, message


def _is_safety_error_entry(code: str | None, message: str | None) -> bool:
    norm_code = (code or "").strip().lower()
    if any(marker in norm_code for marker in _SAFETY_ERROR_MARKERS):
        return True
    norm_msg = (
        (message or "")
        .lower()
        .replace("safety_settings", "")
        .replace("safety_setting", "")
    )
    return any(marker in norm_msg for marker in _SAFETY_ERROR_MARKERS)


def _is_context_length_error_entry(code: str | None, message: str | None) -> bool:
    combined = f"{code or ''} {message or ''}".lower()
    return any(marker in combined for marker in _CONTEXT_LENGTH_ERROR_MARKERS)


def _collect_interaction_error_entries(
    interaction: Any,
) -> list[tuple[str | None, str | None]]:
    """Collect `(code, message)` tuples from `interaction.errors` and step errors."""
    entries: list[tuple[str | None, str | None]] = []

    raw_errors = _attr_or_key(interaction, "errors")
    if isinstance(raw_errors, Sequence) and not isinstance(raw_errors, str):
        for err in raw_errors:
            code, msg = _error_code_and_message(err)
            if code is not None or msg is not None:
                entries.append((code, msg))

    steps = _attr_or_key(interaction, "steps")
    if isinstance(steps, Sequence) and not isinstance(steps, str):
        for step in steps:
            if _as_str(_attr_or_key(step, "type")) == "model_output":
                step_err = _attr_or_key(step, "error")
                if step_err is not None:
                    code, msg = _error_code_and_message(step_err)
                    if code is not None or msg is not None:
                        entries.append((code, msg))

    return entries


def interactions_status_to_stop_reason(
    status: str | None,
    *,
    has_tool_calls: bool = False,
    errors: Sequence[Any] | None = None,
    has_safety_error: bool = False,
    has_context_length_error: bool = False,
) -> StopReason:
    """Map Interactions `status`, tool calls, and errors to Inspect `StopReason`."""
    safety_err = has_safety_error
    context_err = has_context_length_error

    if errors:
        for err in errors:
            code, msg = _error_code_and_message(err)
            if _is_safety_error_entry(code, msg):
                safety_err = True
            if _is_context_length_error_entry(code, msg):
                context_err = True

    if safety_err:
        return "content_filter"
    if context_err:
        return "model_length"

    norm_status = _as_str(status)
    if norm_status is not None:
        norm_status = norm_status.strip().lower()

    if norm_status == "completed":
        return "tool_calls" if has_tool_calls else "stop"
    if norm_status == "requires_action":
        return "tool_calls"
    if norm_status in ("incomplete", "budget_exceeded", "requires_continuation"):
        return "max_tokens"
    if norm_status in ("failed", "cancelled", "in_progress", "queued", "idle"):
        return "unknown"
    return "tool_calls" if has_tool_calls else "unknown"


def interactions_stop_details(interaction: Any) -> StopDetails | None:
    """Extract normalized `StopDetails` from `interaction.errors` or step errors."""

    def _extract() -> StopDetails | None:
        status = _as_str(_attr_or_key(interaction, "status"))
        norm_status = status.strip().lower() if status else None
        entries = _collect_interaction_error_entries(interaction)

        if entries:
            categories: list[StopCategory] = []
            messages: list[str] = []
            primary_type: str | None = None
            for code, msg in entries:
                if primary_type is None and code is not None:
                    primary_type = code
                if msg:
                    messages.append(msg)
                if _is_safety_error_entry(code, msg):
                    categories.append(StopCategory(category=code or "safety"))

            explanation = (
                "; ".join(messages)
                if messages
                else (
                    f"Interaction error ({primary_type})"
                    if primary_type is not None
                    else None
                )
            )
            return StopDetails(
                type=primary_type or norm_status,
                explanation=explanation,
                categories=categories,
            )

        if norm_status in (
            "incomplete",
            "budget_exceeded",
            "failed",
            "cancelled",
            "requires_continuation",
            "in_progress",
            "queued",
            "idle",
        ):
            return StopDetails(
                type=norm_status,
                explanation=f"Interaction ended with status '{norm_status}'.",
            )
        return None

    return collect_stop_details("google_interactions", logger, _extract)


def _output_media_to_content(item: Any) -> Content | None:
    """Convert an Interactions output media Content item to Inspect `Content`."""
    item_type = _as_str(_attr_or_key(item, "type"))
    data = _as_str(_attr_or_key(item, "data"))
    uri = _as_str(_attr_or_key(item, "uri"))
    mime_type = _as_str(_attr_or_key(item, "mime_type"))

    if item_type == "image":
        src = as_data_uri(mime_type or "image/png", data) if data else uri
        if not src:
            return None
        return ContentImage(image=src)

    if item_type == "audio":
        src = as_data_uri(mime_type or "audio/wav", data) if data else uri
        if not src:
            return None
        audio_hint = (mime_type or uri or "").lower()
        audio_fmt: ContentAudioFormat = (
            "mp3" if ("mp3" in audio_hint or "mpeg" in audio_hint) else "wav"
        )
        return ContentAudio(audio=src, format=audio_fmt)

    if item_type == "video":
        src = as_data_uri(mime_type or "video/mp4", data) if data else uri
        if not src:
            return None
        video_hint = (mime_type or uri or "").lower()
        video_fmt: ContentVideoFormat
        if "mov" in video_hint or "quicktime" in video_hint:
            video_fmt = "mov"
        elif "mpeg" in video_hint or "mpg" in video_hint:
            video_fmt = "mpeg"
        else:
            video_fmt = "mp4"
        return ContentVideo(video=src, format=video_fmt)

    if item_type == "document":
        src = as_data_uri(mime_type or "application/pdf", data) if data else uri
        if not src:
            return None
        return ContentDocument(
            document=src,
            mime_type=mime_type or "application/pdf",
        )

    return None


def _stringify_wire_value(value: Any) -> str:
    """Format a wire arguments/result value as a clean string for `ContentToolUse`."""
    serialized = serialize_interactions_obj(value)
    if serialized is None:
        return ""
    if isinstance(serialized, str):
        return serialized
    return json.dumps(serialized, ensure_ascii=False)


def _format_server_tool_result(
    result_steps: Sequence[Any],
) -> tuple[str, str | None]:
    """Extract `(result_str, error_str)` from paired server-tool result steps."""
    if not result_steps:
        return "", None

    result_parts: list[str] = []
    error_parts: list[str] = []

    for rstep in result_steps:
        is_error = _attr_or_key(rstep, "is_error") is True
        raw_result = _attr_or_key(rstep, "result")
        result_str = _stringify_wire_value(raw_result)
        if not result_str:
            serialized = serialize_interactions_obj(rstep)
            if isinstance(serialized, dict):
                rest = {
                    k: v
                    for k, v in serialized.items()
                    if k not in ("type", "call_id", "is_error", "signature")
                }
                if rest:
                    result_str = json.dumps(rest, ensure_ascii=False)
        if is_error:
            error_parts.append(result_str or "Server tool error")
        elif result_str:
            result_parts.append(result_str)

    return "\n".join(result_parts), ("\n".join(error_parts) if error_parts else None)


def _server_tool_use_from_steps(
    call_step: Any,
    result_steps: Sequence[Any],
    spec: _ServerToolSpec,
) -> ContentToolUse:
    """Build a `ContentToolUse` from a server-tool call step and paired results."""
    call_id = _as_str(_attr_or_key(call_step, "id")) or ""
    name = _as_str(_attr_or_key(call_step, "name")) or spec.default_name
    context = _as_str(_attr_or_key(call_step, "server_name"))
    arguments_str = _stringify_wire_value(_attr_or_key(call_step, "arguments"))
    result_str, error_str = _format_server_tool_result(result_steps)

    raw_steps: list[JsonValue] = [serialize_interactions_obj(call_step)]
    for rstep in result_steps:
        raw_steps.append(serialize_interactions_obj(rstep))

    return ContentToolUse(
        tool_type=spec.tool_type,
        id=call_id,
        name=name,
        context=context,
        arguments=arguments_str,
        result=result_str,
        error=error_str,
        internal={INTERACTIONS_STEPS_KEY: raw_steps},
    )


def _orphan_server_tool_use(
    result_step: Any,
    spec: _ServerToolSpec,
) -> ContentToolUse:
    """Build a `ContentToolUse` for an unpaired server-tool result step."""
    call_id = _as_str(_attr_or_key(result_step, "call_id")) or ""
    name = _as_str(_attr_or_key(result_step, "name")) or spec.default_name
    context = _as_str(_attr_or_key(result_step, "server_name"))
    result_str, error_str = _format_server_tool_result([result_step])
    raw_steps: list[JsonValue] = [serialize_interactions_obj(result_step)]

    return ContentToolUse(
        tool_type=spec.tool_type,
        id=call_id,
        name=name,
        context=context,
        arguments="",
        result=result_str,
        error=error_str,
        internal={INTERACTIONS_STEPS_KEY: raw_steps},
    )


def interactions_chat_choices(
    interaction: Any,
    model_name: str,
    *,
    computer_use: bool = False,
) -> list[ChatCompletionChoice]:
    """Parse all `interaction.steps` into Inspect `[ChatCompletionChoice]`.

    Always iterates the complete `interaction.steps` list (never the truncated
    `interaction.output_text` helper) and pre-indexes server-tool result steps by
    `call_id` so server tools in any position relative to `model_output` pair
    cleanly.
    """
    raw_steps = _attr_or_key(interaction, "steps")
    steps: list[Any] = (
        list(raw_steps)
        if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, str)
        else []
    )

    # Pre-index server-tool *_call and *_result steps by (result_type, call_id)
    calls_by_key: dict[tuple[str, str], list[int]] = {}
    results_by_key: dict[tuple[str, str], list[tuple[int, Any]]] = {}
    for idx, step in enumerate(steps):
        step_type = _as_str(_attr_or_key(step, "type"))
        if step_type in _SERVER_TOOL_CALL_SPECS:
            spec = _SERVER_TOOL_CALL_SPECS[step_type]
            call_id = _as_str(_attr_or_key(step, "id")) or ""
            calls_by_key.setdefault((spec.result_type, call_id), []).append(idx)
        elif step_type in _SERVER_TOOL_RESULT_SPECS:
            call_id = _as_str(_attr_or_key(step, "call_id")) or ""
            results_by_key.setdefault((step_type, call_id), []).append((idx, step))

    consumed_result_indices: set[int] = set()
    content_blocks: list[Content] = []
    tool_calls: list[ToolCall] = []
    call_positions: list[tuple[int, str]] = []

    for idx, step in enumerate(steps):
        if idx in consumed_result_indices:
            continue
        step_type = _as_str(_attr_or_key(step, "type"))
        if not step_type or step_type == "UNKNOWN":
            continue

        if step_type == "thought":
            signature = _as_str(_attr_or_key(step, "signature"))
            summary_items = _attr_or_key(step, "summary")
            summary_chunks: list[str] = []
            if isinstance(summary_items, Sequence) and not isinstance(
                summary_items, str
            ):
                for s_item in summary_items:
                    if _as_str(_attr_or_key(s_item, "type")) == "text":
                        s_text = _as_str(_attr_or_key(s_item, "text"))
                        if s_text:
                            summary_chunks.append(s_text)
            summary_text = "\n".join(summary_chunks) if summary_chunks else None
            if signature:
                content_blocks.append(
                    ContentReasoning(
                        reasoning=signature,
                        signature=signature,
                        summary=summary_text,
                        redacted=True,
                        internal={INTERACTIONS_THOUGHT_KEY: True},
                    )
                )
            elif summary_text:
                content_blocks.append(
                    ContentReasoning(
                        reasoning=summary_text,
                        redacted=False,
                        internal={INTERACTIONS_THOUGHT_KEY: True},
                    )
                )

        elif step_type == "model_output":
            items = _attr_or_key(step, "content")
            if isinstance(items, Sequence) and not isinstance(items, str):
                for item in items:
                    item_type = _as_str(_attr_or_key(item, "type"))
                    if not item_type or item_type == "UNKNOWN":
                        continue
                    if item_type == "text":
                        text = _as_str(_attr_or_key(item, "text")) or ""
                        annotations = _attr_or_key(item, "annotations")
                        citations = interactions_citations_from_annotations(
                            text,
                            annotations
                            if isinstance(annotations, Sequence)
                            and not isinstance(annotations, str)
                            else None,
                        )
                        if text or citations:
                            content_blocks.append(
                                ContentText(text=text, citations=citations)
                            )
                    else:
                        media_content = _output_media_to_content(item)
                        if media_content is not None:
                            content_blocks.append(media_content)

        elif step_type == "function_call":
            call_id = _as_str(_attr_or_key(step, "id")) or ""
            fn_name = _as_str(_attr_or_key(step, "name")) or ""
            raw_args = _attr_or_key(step, "arguments")
            serialized_args = serialize_interactions_obj(raw_args)
            args: dict[str, Any] = (
                serialized_args if isinstance(serialized_args, dict) else {}
            )
            cleaned_args = {k: v for k, v in args.items() if k != "safety_decision"}

            if computer_use and fn_name in GEMINI_COMPUTER_ACTIONS:
                tc = tool_call_from_gemini_computer_action(
                    FunctionCall(name=fn_name, args=cleaned_args),
                    call_id=call_id or None,
                )
                anchor_internal: dict[str, JsonValue] = {
                    GEMINI_FUNCTION_CALL_ID_KEY: tc.id,
                    GEMINI_FUNCTION_KEY: "computer",
                    GEMINI_COMPUTER_ACTION_KEY: fn_name,
                    GEMINI_COMPUTER_ARGS_KEY: cleaned_args,
                }
                tool_calls.append(tc)
                content_blocks.append(
                    ContentReasoning(
                        reasoning="",
                        redacted=True,
                        internal=anchor_internal,
                    )
                )
            else:
                tc = ToolCall(id=call_id, function=fn_name, arguments=cleaned_args)
                tool_calls.append(tc)
                call_positions.append((len(content_blocks), tc.id))

        elif step_type in _SERVER_TOOL_CALL_SPECS:
            spec = _SERVER_TOOL_CALL_SPECS[step_type]
            call_id = _as_str(_attr_or_key(step, "id")) or ""
            key = (spec.result_type, call_id)
            matched_pairs = results_by_key.get(key, [])
            call_indices = calls_by_key.get(key, [])
            matched_results: list[Any] = []
            if call_id and len(call_indices) <= 1:
                for r_idx, r_step in matched_pairs:
                    if r_idx not in consumed_result_indices:
                        consumed_result_indices.add(r_idx)
                        matched_results.append(r_step)
            else:
                call_pos = call_indices.index(idx)
                next_call_idx = (
                    call_indices[call_pos + 1]
                    if call_pos + 1 < len(call_indices)
                    else len(steps)
                )
                for r_idx, r_step in matched_pairs:
                    if (
                        r_idx not in consumed_result_indices
                        and idx < r_idx < next_call_idx
                    ):
                        consumed_result_indices.add(r_idx)
                        matched_results.append(r_step)
                if not matched_results:
                    for r_idx, r_step in matched_pairs:
                        if r_idx not in consumed_result_indices and r_idx > idx:
                            consumed_result_indices.add(r_idx)
                            matched_results.append(r_step)
                            break
            content_blocks.append(
                _server_tool_use_from_steps(step, matched_results, spec)
            )

        elif step_type in _SERVER_TOOL_RESULT_SPECS:
            consumed_result_indices.add(idx)
            spec = _SERVER_TOOL_RESULT_SPECS[step_type]
            content_blocks.append(_orphan_server_tool_use(step, spec))

    resolved_model = _as_str(_attr_or_key(interaction, "model")) or model_name
    interaction_id = _as_str(_attr_or_key(interaction, "id")) or None
    msg_meta_dict: dict[str, Any] = {}
    if interaction_id is not None:
        msg_meta_dict[INTERACTIONS_RESPONSE_ID_KEY] = interaction_id
    if any(pos < len(content_blocks) for pos, _ in call_positions):
        msg_meta_dict[INTERACTIONS_CALL_POSITIONS_KEY] = [
            [pos, cid] for pos, cid in call_positions
        ]
    msg_metadata: dict[str, Any] | None = msg_meta_dict or None

    message = ChatMessageAssistant(
        content=content_blocks if content_blocks else "",
        tool_calls=tool_calls or None,
        model=resolved_model,
        source="generate",
        metadata=msg_metadata,
    )

    error_entries = _collect_interaction_error_entries(interaction)
    has_safety = any(_is_safety_error_entry(code, msg) for code, msg in error_entries)
    has_context = any(
        _is_context_length_error_entry(code, msg) for code, msg in error_entries
    )
    status = _as_str(_attr_or_key(interaction, "status"))
    stop_reason = interactions_status_to_stop_reason(
        status,
        has_tool_calls=bool(tool_calls),
        has_safety_error=has_safety,
        has_context_length_error=has_context,
    )
    stop_details = interactions_stop_details(interaction)

    return [
        ChatCompletionChoice(
            message=message,
            stop_reason=stop_reason,
            stop_details=stop_details,
        )
    ]


def _extract_usage_details(usage: Any) -> dict[str, Any] | None:
    """Extract modality breakdowns, tool-use/grounding counts, and extra wire fields."""
    if usage is None or _is_unset(usage):
        return None
    serialized = serialize_interactions_obj(usage)
    if not isinstance(serialized, dict):
        return None

    details: dict[str, Any] = {}
    for k, v in serialized.items():
        if k in _BASIC_USAGE_KEYS:
            continue
        if v is None:
            continue
        details[k] = v

    return details or None


def _build_interaction_metadata(
    interaction: Any,
    *,
    response_id: str | None,
    request_previous_interaction_id: str | None,
) -> dict[str, Any] | None:
    """Build JSON-serializable `ModelOutput.metadata` for an Interactions response."""
    meta: dict[str, Any] = {}

    if response_id is not None:
        meta["interaction_id"] = response_id

    status = _as_str(_attr_or_key(interaction, "status"))
    if status:
        meta["status"] = status

    prev_id = (
        _as_str(_attr_or_key(interaction, "previous_interaction_id"))
        or request_previous_interaction_id
        or None
    )
    if prev_id:
        meta["previous_interaction_id"] = prev_id

    continuation_ids = _attr_or_key(interaction, "continuation_ids")
    if isinstance(continuation_ids, Sequence) and not isinstance(continuation_ids, str):
        serialized_cont = serialize_interactions_obj(list(continuation_ids))
        if serialized_cont:
            meta["continuation_ids"] = serialized_cont

    service_tier = _as_str(_attr_or_key(interaction, "service_tier"))
    if service_tier:
        meta["service_tier"] = service_tier

    created = _as_str(_attr_or_key(interaction, "created"))
    if created:
        meta["created"] = created

    updated = _as_str(_attr_or_key(interaction, "updated"))
    if updated:
        meta["updated"] = updated

    usage_details = _extract_usage_details(_attr_or_key(interaction, "usage"))
    if usage_details:
        meta["usage_details"] = usage_details

    errors = _attr_or_key(interaction, "errors")
    if isinstance(errors, Sequence) and not isinstance(errors, str) and len(errors) > 0:
        serialized_errors = serialize_interactions_obj(list(errors))
        if serialized_errors:
            meta["errors"] = serialized_errors

    if not meta:
        return None
    serialized_meta = serialize_interactions_obj(meta)
    return (
        serialized_meta
        if isinstance(serialized_meta, dict) and serialized_meta
        else None
    )


def interactions_model_output(
    interaction: Any,
    model_name: str,
    *,
    first_hop_input_tokens: int | None = None,
    request_previous_interaction_id: str | None = None,
    computer_use: bool = False,
) -> ModelOutput:
    """Build a complete Inspect `ModelOutput` from an Interactions API response."""
    choices = interactions_chat_choices(
        interaction, model_name, computer_use=computer_use
    )
    raw_usage = _attr_or_key(interaction, "usage")
    usage = interactions_usage_to_model_usage(raw_usage)

    raw_id = _as_str(_attr_or_key(interaction, "id"))
    response_id = raw_id if raw_id else None

    if first_hop_input_tokens is not None:
        input_context_tokens: int | None = first_hop_input_tokens
    else:
        initial_in = _optional_int(raw_usage, "initial_input_tokens")
        total_in = _optional_int(raw_usage, "total_input_tokens")
        input_context_tokens = initial_in if initial_in is not None else total_in

    resolved_model = _as_str(_attr_or_key(interaction, "model")) or model_name
    metadata = _build_interaction_metadata(
        interaction,
        response_id=response_id,
        request_previous_interaction_id=request_previous_interaction_id,
    )

    error_msg: str | None = None
    if (
        choices
        and choices[0].stop_reason == "content_filter"
        and choices[0].stop_details is not None
        and choices[0].stop_details.explanation
    ):
        error_msg = choices[0].stop_details.explanation

    return ModelOutput(
        model=resolved_model,
        choices=choices,
        usage=usage,
        input_context_tokens=input_context_tokens,
        metadata=metadata,
        error=error_msg,
        response_id=response_id,
    )
