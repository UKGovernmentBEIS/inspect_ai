"""Protocol conversion for Google's Gemini Interactions API.

Converts between Inspect AI types (`ChatMessage`, `ToolInfo`, `ToolChoice`,
`GenerateConfig`, `SafetySettingDict`, `ModelOutput`, `ModelUsage`, `Citation`)
and `google.genai` Interactions wire payloads uniformly across the Gemini
Developer API and Vertex AI, without backend-specific shims.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import mimetypes
from collections.abc import Mapping, Sequence
from enum import Enum
from logging import getLogger
from typing import Any, Literal, NamedTuple, Protocol, TypeGuard, cast
from urllib.parse import urlparse

from google.genai.types import (
    FunctionCall,
    HarmBlockThreshold,
    HarmCategory,
    SafetySetting,
    SafetySettingDict,
)
from pydantic import BaseModel as PydanticBaseModel
from pydantic import JsonValue
from shortuuid import uuid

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
from inspect_ai.model._call_tools import parse_tool_call
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._compaction.edit import TOOL_RESULT_REMOVED, is_result_cleared
from inspect_ai.model._generate_config import (
    GenerateConfig,
    has_image_output,
    image_output_config,
)
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    StopCategory,
    StopDetails,
    StopReason,
    collect_stop_details,
)
from inspect_ai.model._providers._google_computer_use import (
    gemini_replay_action_name,
    gemini_replay_args,
    maybe_computer_use_tool,
    tool_call_from_gemini_computer_action,
)
from inspect_ai.model._providers._google_computer_use_name import (
    GEMINI_COMPUTER_ACTIONS,
)
from inspect_ai.model._providers._google_reasoning import (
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
from inspect_ai.tool import ToolCall, ToolChoice, ToolFunction, ToolInfo
from inspect_ai.tool._mcp._remote import is_mcp_server_tool, mcp_server_config
from inspect_ai.tool._tool_info import REDACTED
from inspect_ai.tool._tools._computer._computer import is_computer_tool_info
from inspect_ai.util._json import json_schema_dump

logger = getLogger(__name__)

# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

INTERACTIONS_STEPS_KEY = "interactions_steps"
"""Key in `ContentToolUse.internal` storing raw server-tool steps for replay."""

INTERACTIONS_THOUGHT_KEY = "google_interactions_thought"
"""Key in `ContentReasoning.internal` marking native Interactions thought steps."""

INTERACTIONS_CALL_THOUGHT_SIG_KEY = "google_interactions_thought_signature"
"""Key in a call anchor's `internal` dict preserving its preceding thought signature."""

INTERACTIONS_SAFETY_DECISION_KEY = "google_interactions_safety_decision"
"""Key in a call anchor's `internal` dict recording a `safety_decision` prompt."""

INTERACTIONS_RESPONSE_ID_KEY = "google_interactions_id"
"""Key in `ChatMessageAssistant.metadata` storing a stored interaction ID."""

INTERACTIONS_CHAIN_STATE_KEY = "google_interactions_chain"
"""Key in `ChatMessageAssistant.metadata` storing `(scope, prefix_hash)` for chaining."""

RAW_TOOL_ARGUMENTS_KEY = "_raw_arguments"
"""Internal transient key carrying malformed streamed JSON arguments to `parse_tool_call`."""

DEFAULT_INTERACTIONS_SAFETY_SETTINGS: tuple[dict[str, str], ...] = (
    {"type": "dangerous_content", "threshold": "off"},
    {"type": "harassment", "threshold": "off"},
    {"type": "hate_speech", "threshold": "off"},
    {"type": "sexually_explicit", "threshold": "off"},
)
"""Default Interactions safety settings, identical across Gemini API and Vertex AI."""

# Canonical blocked-generation error codes defined by the Interactions API.
INTERACTIONS_BLOCKED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "safety",
        "recitation",
        "language",
        "prohibited_content",
        "spii",
        "blocklist",
        "image_safety",
        "image_prohibited_content",
        "image_recitation",
        "image_other",
        "content_blocked",
        "escalation",
        "pup_limited_disabled",
        "jailbreak",
        "model_armor",
    }
)

INTERACTIONS_MAX_TOKENS_ERROR_CODES: frozenset[str] = frozenset(
    {"agent_max_token_limit"}
)

INTERACTIONS_CONTEXT_OVERFLOW_CODES: frozenset[str] = frozenset(
    {"context_length_exceeded"}
)

# Exact server prompt-length error phrases (mirrors `google.py` without matching
# `max_output_tokens`, schema validation, or generic parameter range 400s).
_CONTEXT_OVERFLOW_PHRASES: tuple[str, ...] = (
    "maximum number of tokens",
    "input tokens exceed",
    "request payload size exceeds the limit",
    "prompt is too long",
)

# Exact Vertex/Gemini prompt-block prefixes emitted with generic invalid_request code.
_BLOCKED_MESSAGE_PREFIXES: tuple[str, ...] = (
    "the prompt is blocked due to ",
    "the response was blocked",
)

_GENERIC_BAD_REQUEST_CODES: frozenset[str] = frozenset(
    {"", "invalid_request", "invalid_argument", "failed_precondition", "400"}
)

# ---------------------------------------------------------------------------
# Internal Constants & Lookup Tables
# ---------------------------------------------------------------------------

_FALLBACK_UNSET_SENTINEL = "__SPEAKEASY_UNSET__"

_MEDIA_TYPES: frozenset[str] = frozenset({"image", "audio", "video", "document"})

_MEDIA_WIRE_KEYS: frozenset[str] = frozenset(
    {"type", "data", "mime_type", "uri", "resolution", "processing", "name"}
)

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

_IMAGE_FORMAT_OPTION_KEYS: dict[str, str] = {
    "aspect_ratio": "aspect_ratio",
    "aspectRatio": "aspect_ratio",
    "image_size": "image_size",
    "imageSize": "image_size",
    "mime_type": "mime_type",
    "mimeType": "mime_type",
    "delivery": "delivery",
}

_FOREIGN_INTERNAL_KEYS: frozenset[str] = frozenset(
    {
        "anthropic",
        "openai",
        "bedrock",
        "grok",
        "mistral",
        "encrypted_content",
        "reasoning_id",
        "thinking_signature",
    }
)

_USAGE_TOKEN_FIELDS: tuple[str, ...] = (
    "total_input_tokens",
    "total_cached_tokens",
    "total_tool_use_tokens",
    "total_output_tokens",
    "total_thought_tokens",
    "total_tokens",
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

# Result step types whose wire `result` field must be a JSON list rather than a string.
_LIST_RESULT_STEP_TYPES: frozenset[str] = frozenset(
    {
        "google_search_result",
        "url_context_result",
        "google_maps_result",
        "file_search_result",
        "retrieval_result",
        "tool_search_result",
        "processing_result",
    }
)

# Built-in tools that require `validated` mode when paired with client functions
# under `tool_choice="auto"`, matching `google.py`.
_VALIDATED_COMBO_TOOL_TYPES: frozenset[str] = frozenset(
    {"google_search", "code_execution"}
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
    """Model capability surface required by Interactions API conversion."""

    def service_model_name(self) -> str: ...
    def model_family(self) -> str: ...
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
    """Resolved effective store and background settings for a request."""

    store: bool | None
    background: bool
    previous_interaction_id: str | None


# ---------------------------------------------------------------------------
# Lazy SDK Sentinel Helpers, Serialization & Log Redaction
# ---------------------------------------------------------------------------


class _GaosSentinels(NamedTuple):
    unset: Any
    unset_type: type[Any] | None
    unset_sentinel: str
    unrecognized_str: type[Any] | None
    unrecognized_int: type[Any] | None


@functools.cache
def _gaos_sentinels() -> _GaosSentinels:
    """Resolve optional `google.genai._gaos.types` sentinels lazily."""
    try:
        from google.genai._gaos.types import (
            UNSET,
            UNSET_SENTINEL,
            UnrecognizedInt,
            UnrecognizedStr,
        )

        return _GaosSentinels(
            unset=UNSET,
            unset_type=type(UNSET),
            unset_sentinel=str(UNSET_SENTINEL),
            unrecognized_str=UnrecognizedStr,
            unrecognized_int=UnrecognizedInt,
        )
    except ImportError:
        return _GaosSentinels(
            unset=object(),
            unset_type=None,
            unset_sentinel=_FALLBACK_UNSET_SENTINEL,
            unrecognized_str=None,
            unrecognized_int=None,
        )


def _is_int(value: Any) -> TypeGuard[int]:
    """Return True when `value` is a true integer (excluding `bool`)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_unset(value: Any) -> bool:
    """Return True if value is the SDK's UNSET object or UNSET_SENTINEL string."""
    sentinels = _gaos_sentinels()
    if value is sentinels.unset:
        return True
    if sentinels.unset_type is not None and isinstance(value, sentinels.unset_type):
        return True
    return isinstance(value, str) and value == sentinels.unset_sentinel


def _attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    """Read an attribute or mapping key safely, treating UNSET as default."""
    if obj is None or _is_unset(obj):
        return default
    val = (
        obj.get(name, default)
        if isinstance(obj, Mapping)
        else getattr(obj, name, default)
    )
    return default if _is_unset(val) else val


def _as_str(value: Any) -> str | None:
    """Convert a string-like value (including `UnrecognizedStr`) to plain `str`."""
    if value is None or _is_unset(value):
        return None
    sentinels = _gaos_sentinels()
    if sentinels.unrecognized_str is not None and isinstance(
        value, sentinels.unrecognized_str
    ):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def serialize_interactions_obj(obj: Any) -> Any:
    """Serialize Interactions SDK models and nested containers to JSON-safe values."""
    if _is_unset(obj):
        return None
    if obj is None or isinstance(obj, bool):
        return obj
    sentinels = _gaos_sentinels()
    if sentinels.unrecognized_str is not None and isinstance(
        obj, sentinels.unrecognized_str
    ):
        return str(obj)
    if sentinels.unrecognized_int is not None and isinstance(
        obj, sentinels.unrecognized_int
    ):
        return int(obj)
    if isinstance(obj, (int, float, str)):
        return obj
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode("ascii")
    if isinstance(obj, Enum):
        return serialize_interactions_obj(obj.value)

    to_dict_fn = getattr(obj, "to_dict", None)
    if callable(to_dict_fn):
        return serialize_interactions_obj(to_dict_fn(mode="json"))

    if isinstance(obj, PydanticBaseModel):
        return serialize_interactions_obj(obj.model_dump(mode="json"))

    if isinstance(obj, Mapping):
        return {
            str(k): serialize_interactions_obj(v)
            for k, v in obj.items()
            if not _is_unset(v)
        }

    if isinstance(obj, (list, tuple)):
        return [serialize_interactions_obj(item) for item in obj if not _is_unset(item)]

    return str(obj)


def interactions_model_call_filter(
    key: JsonValue | None, value: JsonValue
) -> JsonValue:
    """Redact inline base64 media payloads in Interactions `ModelCall` logs.

    Requires `mime_type` and wire-only media keys so client function arguments
    or results with arbitrary `{"type": "document", "data": ...}` stay intact.
    """
    del key
    if isinstance(value, dict):
        media_type = value.get("type")
        media_data = value.get("data")
        mime_type = value.get("mime_type")
        if (
            isinstance(media_type, str)
            and media_type in _MEDIA_TYPES
            and isinstance(media_data, str)
            and len(media_data) > 0
            and isinstance(mime_type, str)
            and len(mime_type) > 0
            and set(value.keys()) <= _MEDIA_WIRE_KEYS
        ):
            return {**value, "data": BASE_64_DATA_REMOVED}
    return value


def redact_interactions_mcp_tools(request: dict[str, Any]) -> dict[str, Any]:
    """Redact `headers` values in `tools[type='mcp_server']` without mutating input."""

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
# Unified Error Code Classification
# ---------------------------------------------------------------------------


def is_interactions_blocked_error(code: str | None, message: str | None) -> bool:
    """Return True if `(code, message)` denotes a safety or policy refusal."""
    norm_code = (code or "").strip().lower()
    if norm_code in INTERACTIONS_BLOCKED_ERROR_CODES:
        return True
    if norm_code in _GENERIC_BAD_REQUEST_CODES and message:
        msg_lower = message.strip().lower()
        if msg_lower.startswith(_BLOCKED_MESSAGE_PREFIXES):
            return True
    return False


def is_interactions_context_overflow(code: str | None, message: str | None) -> bool:
    """Return True if `(code, message)` denotes prompt context-length overflow."""
    norm_code = (code or "").strip().lower()
    if norm_code in INTERACTIONS_CONTEXT_OVERFLOW_CODES:
        return True
    if message:
        msg_lower = message.lower()
        if "max_output_tokens" in msg_lower or "maxoutputtokens" in msg_lower:
            return False
        if any(phrase in msg_lower for phrase in _CONTEXT_OVERFLOW_PHRASES):
            return True
    return False


def is_interactions_max_tokens_error(code: str | None) -> bool:
    """Return True if `code` denotes an Interactions output/agent token cap."""
    return (code or "").strip().lower() in INTERACTIONS_MAX_TOKENS_ERROR_CODES


# ---------------------------------------------------------------------------
# Provenance, Stateful Chaining & Store Mode Resolution
# ---------------------------------------------------------------------------


def _is_google_model_name(model: str | None) -> bool:
    """Return True if `model` identifies a Google/Gemini model or is unset."""
    if not model:
        return True
    norm = model.strip().lower()
    if norm.startswith(
        ("google/", "vertex/", "models/", "publishers/google/", "gemini")
    ):
        return True
    if "/" in norm:
        return False
    return "gemini" in norm or "gemma" in norm


def compute_messages_chain_hash(messages: Sequence[ChatMessage]) -> str:
    """Compute a deterministic digest of wire-visible non-system message history.

    Excludes Inspect-only envelope fields (`id`, `source`, `model`, `metadata`)
    that `Model.generate` may normalize after provider return, while hashing
    every wire-relevant field (`role`, `content`, `tool_calls`, `tool_call_id`,
    `function`, `error`) plus any stored `INTERACTIONS_RESPONSE_ID_KEY` so any
    compaction, content edit, tool edit, deletion, reordering, or message
    insertion invalidates the digest.
    """
    hasher = hashlib.sha256()
    for msg in messages:
        if isinstance(msg, ChatMessageSystem):
            continue
        dumped = msg.model_dump(
            mode="json",
            exclude={"id", "source", "model", "metadata"},
        )
        if isinstance(msg, ChatMessageAssistant) and isinstance(msg.metadata, dict):
            stored_id = msg.metadata.get(INTERACTIONS_RESPONSE_ID_KEY)
            if isinstance(stored_id, str) and stored_id:
                dumped["_stored_id"] = stored_id
        payload = json.dumps(
            dumped, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        hasher.update(payload.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def stamp_stored_interaction_message(
    message: ChatMessageAssistant,
    *,
    interaction_id: str,
    prior_messages: Sequence[ChatMessage],
    chain_scope: str | None = None,
) -> None:
    """Record a stored `interaction_id` and verified prefix state on `message`."""
    metadata = dict(message.metadata) if isinstance(message.metadata, dict) else {}
    metadata[INTERACTIONS_RESPONSE_ID_KEY] = interaction_id
    message.metadata = metadata
    prefix_hash = compute_messages_chain_hash([*prior_messages, message])
    chain_state: dict[str, str] = {"prefix_hash": prefix_hash}
    if chain_scope:
        chain_state["scope"] = chain_scope
    metadata[INTERACTIONS_CHAIN_STATE_KEY] = chain_state
    message.metadata = metadata


def _message_interaction_id(message: ChatMessage) -> str | None:
    """Extract a non-empty stored interaction ID from a Google assistant message."""
    if not isinstance(message, ChatMessageAssistant) or not isinstance(
        message.metadata, dict
    ):
        return None
    has_google_key = INTERACTIONS_RESPONSE_ID_KEY in message.metadata
    if not has_google_key and not _is_google_model_name(message.model):
        return None
    if has_google_key and message.model:
        # Reject foreign-provider messages even if metadata was copied across turns,
        # while allowing custom Google/Vertex model names stamped with chain state.
        has_chain_state = isinstance(
            message.metadata.get(INTERACTIONS_CHAIN_STATE_KEY), Mapping
        )
        if not has_chain_state and not _is_google_model_name(message.model):
            return None
    for key in (INTERACTIONS_RESPONSE_ID_KEY, "interaction_id"):
        val = message.metadata.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _chain_state_valid(
    messages: Sequence[ChatMessage],
    idx: int,
    *,
    chain_scope: str | None,
) -> bool:
    """Verify prefix integrity and endpoint/model scope for `messages[idx]`."""
    msg = messages[idx]
    if not isinstance(msg, ChatMessageAssistant) or not isinstance(msg.metadata, dict):
        return False
    raw_state = msg.metadata.get(INTERACTIONS_CHAIN_STATE_KEY)
    if not isinstance(raw_state, Mapping):
        # Unstamped ID (e.g. caller-supplied metadata): require matching model if present.
        return _is_google_model_name(msg.model)
    stored_scope = raw_state.get("scope")
    if (
        chain_scope is not None
        and isinstance(stored_scope, str)
        and stored_scope
        and stored_scope != chain_scope
    ):
        return False
    stored_hash = raw_state.get("prefix_hash")
    if isinstance(stored_hash, str) and stored_hash:
        expected_hash = compute_messages_chain_hash(messages[: idx + 1])
        if stored_hash != expected_hash:
            return False
    return True


def find_previous_interaction_id(
    messages: Sequence[ChatMessage],
) -> tuple[str | None, int | None]:
    """Return `(interaction_id, index)` for the latest stored Google assistant message."""
    for idx in range(len(messages) - 1, -1, -1):
        interaction_id = _message_interaction_id(messages[idx])
        if interaction_id is not None:
            return interaction_id, idx
    return None, None


def _has_trailing_non_system_messages(
    messages: Sequence[ChatMessage], after_index: int
) -> bool:
    """Return True if at least one non-system message follows `after_index`."""
    return after_index + 1 < len(messages) and any(
        not isinstance(m, ChatMessageSystem) for m in messages[after_index + 1 :]
    )


def resolve_stateful_chain(
    messages: Sequence[ChatMessage],
    *,
    explicit_previous_interaction_id: str | None = None,
    chain_scope: str | None = None,
) -> StatefulChainSlice:
    """Resolve `previous_interaction_id` and slice trailing unsent messages.

    For automatic chaining (`explicit_previous_interaction_id is None`), inspects
    only the most recent assistant message and verifies prefix hash plus
    `(backend, model, endpoint)` scope so compacted, edited, injected, or
    cross-model histories fall back cleanly to full stateless replay.

    For explicit `previous_interaction_id`, slices after the matching assistant
    message when present with trailing turns and valid prefix state; drops the ID
    if it refers to the final message or a mutated prefix; and forwards external
    IDs (absent from `messages`) with `messages` untouched so delta-only callers
    can resume server-stored interactions directly.
    """
    msg_list = list(messages)
    if explicit_previous_interaction_id is not None:
        if not explicit_previous_interaction_id:
            return StatefulChainSlice(None, msg_list, None)
        for idx in range(len(msg_list) - 1, -1, -1):
            if (
                _message_interaction_id(msg_list[idx])
                == explicit_previous_interaction_id
            ):
                if _has_trailing_non_system_messages(
                    msg_list, idx
                ) and _chain_state_valid(msg_list, idx, chain_scope=chain_scope):
                    return StatefulChainSlice(
                        previous_interaction_id=explicit_previous_interaction_id,
                        messages=msg_list[idx + 1 :],
                        resumed_from_index=idx,
                    )
                return StatefulChainSlice(None, msg_list, None)
        # Forward an external `previous_interaction_id` only for delta-only inputs
        # (no prior assistant turns); otherwise replay full history without an
        # unmatched ID that would duplicate prior turns server-side.
        if not any(isinstance(m, ChatMessageAssistant) for m in msg_list):
            return StatefulChainSlice(
                previous_interaction_id=explicit_previous_interaction_id,
                messages=msg_list,
                resumed_from_index=None,
            )
        return StatefulChainSlice(None, msg_list, None)

    for idx in range(len(msg_list) - 1, -1, -1):
        if isinstance(msg_list[idx], ChatMessageAssistant):
            prev_id = _message_interaction_id(msg_list[idx])
            if (
                prev_id is not None
                and _has_trailing_non_system_messages(msg_list, idx)
                and _chain_state_valid(msg_list, idx, chain_scope=chain_scope)
            ):
                return StatefulChainSlice(
                    previous_interaction_id=prev_id,
                    messages=msg_list[idx + 1 :],
                    resumed_from_index=idx,
                )
            break
    return StatefulChainSlice(None, msg_list, None)


def resolve_store_mode(
    *,
    interactions_store: bool | None,
    background: bool | None,
    previous_interaction_id: str | None,
    is_agent: bool = False,
) -> ResolvedStoreMode:
    """Resolve effective `store` and `background` settings without backend shims.

    Model interactions default to `store=False` unless `interactions_store=True`,
    `background=True`, or `previous_interaction_id` is set (mirroring
    `openai_responses.py`). Agent interactions omit `store` unless explicitly
    configured so server-managed agent defaults apply.
    """
    effective_prev_id = previous_interaction_id or None
    effective_background = bool(background)
    if (
        interactions_store is True
        or effective_background
        or effective_prev_id is not None
    ):
        store: bool | None = True
    elif interactions_store is False:
        store = False
    elif is_agent:
        store = None
    else:
        store = False
    return ResolvedStoreMode(
        store=store,
        background=effective_background,
        previous_interaction_id=effective_prev_id,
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
    return "video/mov" if mime_type.lower() == "video/quicktime" else mime_type


def _normalize_processing(processing: Any) -> Any:
    """Normalize media `processing` option to lowercase wire format."""
    if isinstance(processing, str):
        return processing.strip().lower() or None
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


def _attach_media_source(
    item: dict[str, Any],
    source: str,
    kind: Literal["image", "audio", "video", "document"],
    *,
    mime_hint: str | None = None,
    omit_uri_mime: bool = False,
    normalize_video: bool = False,
) -> None:
    """Populate `data`/`uri` and `mime_type` on a wire media block."""
    if not is_data_uri(source) and _is_remote_media_uri(source):
        item["uri"] = source
        if not omit_uri_mime and mime_hint:
            item["mime_type"] = (
                _normalize_video_mime_type(mime_hint) if normalize_video else mime_hint
            )
        return

    raw_bytes, mime_type = inline_media_data(source, kind, mime_type_hint=mime_hint)
    item["data"] = base64.b64encode(raw_bytes).decode("ascii")
    item["mime_type"] = (
        _normalize_video_mime_type(mime_type) if normalize_video else mime_type
    )


def _media_content_to_dict(
    content: ContentImage | ContentAudio | ContentVideo | ContentDocument,
) -> dict[str, Any]:
    """Convert an Inspect media content block to an Interactions wire dict."""
    internal = content.internal if isinstance(content.internal, dict) else {}

    if isinstance(content, ContentImage):
        item: dict[str, Any] = {"type": "image"}
        guessed: str | None = None
        if not is_data_uri(content.image) and _is_remote_media_uri(content.image):
            candidate, _ = mimetypes.guess_type(content.image)
            if candidate and candidate.startswith("image/"):
                guessed = candidate
        _attach_media_source(item, content.image, "image", mime_hint=guessed)
        resolution = _IMAGE_DETAIL_TO_RESOLUTION.get(content.detail)
        raw_res = internal.get("resolution")
        if resolution is None and isinstance(raw_res, str) and raw_res.strip():
            resolution = raw_res.strip().lower()
        if resolution is not None:
            item["resolution"] = resolution
        return item

    if isinstance(content, ContentAudio):
        hint = "audio/mpeg" if content.format == "mp3" else "audio/wav"
        item = {"type": "audio"}
        _attach_media_source(item, content.audio, "audio", mime_hint=hint)
        proc = _normalize_processing(internal.get("processing"))
        if proc is not None:
            item["processing"] = proc
        return item

    if isinstance(content, ContentVideo):
        hint = _VIDEO_MIME_BY_FORMAT[content.format]
        item = {"type": "video"}
        _attach_media_source(
            item,
            content.video,
            "video",
            mime_hint=hint,
            omit_uri_mime=_is_youtube_url(content.video),
            normalize_video=True,
        )
        if internal.get("video_metadata") is not None:
            warn_once(
                logger,
                "Gemini Interactions API does not support video_metadata "
                "(fps/start_offset/end_offset); ignoring.",
            )
        raw_name = internal.get("name")
        if isinstance(raw_name, str) and raw_name:
            item["name"] = raw_name
        raw_res = internal.get("resolution")
        if isinstance(raw_res, str) and raw_res.strip():
            item["resolution"] = raw_res.strip().lower()
        proc = _normalize_processing(internal.get("processing"))
        if proc is not None:
            item["processing"] = proc
        return item

    # ContentDocument
    item = {"type": "document"}
    _attach_media_source(
        item, content.document, "document", mime_hint=content.mime_type or None
    )
    raw_res = internal.get("resolution")
    if isinstance(raw_res, str) and raw_res.strip():
        item["resolution"] = raw_res.strip().lower()
    proc = _normalize_processing(internal.get("processing"))
    if proc is not None:
        item["processing"] = proc
    return item


def _has_google_reasoning_provenance(
    part: ContentReasoning, message: ChatMessageAssistant
) -> bool:
    """Return True if `part` originated from a Google model (positive provenance)."""
    internal = part.internal if isinstance(part.internal, dict) else {}
    if (
        internal.get(INTERACTIONS_THOUGHT_KEY)
        or GEMINI_FUNCTION_CALL_ID_KEY in internal
    ):
        return True
    if any(k in internal for k in _FOREIGN_INTERNAL_KEYS):
        return False
    provider = internal.get("provider")
    if isinstance(provider, str) and provider.strip():
        return provider.strip().lower().startswith(("google", "gemini"))
    # OpenAI Responses reasoning IDs start with `rs_`.
    if isinstance(part.signature, str) and part.signature.startswith("rs_"):
        return False
    if part.redacted and part.reasoning.startswith("rs_"):
        return False
    return _is_google_model_name(message.model)


def _extract_thought_step(
    part: ContentReasoning, message: ChatMessageAssistant
) -> dict[str, Any] | None:
    """Convert a Google `ContentReasoning` block to a `thought` step dict."""
    if not _has_google_reasoning_provenance(part, message):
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

    return step if len(step) > 1 else None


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
    *,
    signature: str | None = None,
) -> dict[str, Any]:
    """Build a `function_call` step dict from an Inspect `ToolCall`."""
    if tool_call.function == "computer":
        sent = computer_calls.get(tool_call.id)
        action_name = gemini_replay_action_name(
            tool_call, sent.action if sent is not None else None
        )
        args = gemini_replay_args(action_name, tool_call, sent)
        step: dict[str, Any] = {
            "type": "function_call",
            "id": tool_call.id,
            "name": action_name,
            "arguments": serialize_interactions_obj(args),
        }
    else:
        step = {
            "type": "function_call",
            "id": tool_call.id,
            "name": tool_call.function,
            "arguments": serialize_interactions_obj(tool_call.arguments),
        }
    if signature:
        step["signature"] = signature
    return step


def _clear_server_tool_result_step(step: dict[str, Any]) -> dict[str, Any]:
    """Clear a server-tool result step while preserving its wire field types."""
    step_type = str(step.get("type") or "")
    updated = dict(step)
    if step_type in _LIST_RESULT_STEP_TYPES:
        if "result" in updated:
            updated["result"] = []
        if "results" in updated and isinstance(updated["results"], list):
            updated["results"] = []
        return updated
    if "result" in updated:
        updated["result"] = (
            [] if isinstance(updated["result"], list) else TOOL_RESULT_REMOVED
        )
    return updated


def _replay_server_tool_use_steps(part: ContentToolUse) -> list[dict[str, Any]]:
    """Convert an Inspect `ContentToolUse` back into Interactions wire steps."""
    cleared = is_result_cleared(part)
    internal = part.internal if isinstance(part.internal, dict) else {}

    stored_steps = internal.get(INTERACTIONS_STEPS_KEY)
    if isinstance(stored_steps, list):
        replayed: list[dict[str, Any]] = []
        for raw_step in stored_steps:
            if not isinstance(raw_step, Mapping):
                continue
            serialized_step = serialize_interactions_obj(raw_step)
            if not isinstance(serialized_step, dict):
                continue
            if cleared and serialized_step.get("type") in _SERVER_TOOL_RESULT_SPECS:
                serialized_step = _clear_server_tool_result_step(serialized_step)
            replayed.append(serialized_step)
        return replayed

    # Cross-replay fallback for `code_execution` captured on GenerateContent when
    # auto-routing transitions a conversation to Interactions on a later turn.
    if part.tool_type == "code_execution":
        call_id = part.id or f"code_exec_{uuid()}"
        lang = (part.name or "python").strip().lower()
        if lang.startswith("language_"):
            lang = lang.removeprefix("language_")
        if lang not in ("python",):
            lang = "python"
        steps: list[dict[str, Any]] = []
        # Preserve any thought_signature captured on GenerateContent's executable_code.
        gemini_parts = internal.get("gemini_parts")
        if isinstance(gemini_parts, list) and gemini_parts:
            first_part = gemini_parts[0]
            if isinstance(first_part, Mapping):
                raw_sig = first_part.get("thought_signature")
                if isinstance(raw_sig, str) and raw_sig:
                    steps.append({"type": "thought", "signature": raw_sig})
        steps.append(
            {
                "type": "code_execution_call",
                "id": call_id,
                "arguments": {"language": lang, "code": part.arguments},
            }
        )
        if part.result or part.error or cleared:
            result_text = (
                TOOL_RESULT_REMOVED
                if cleared
                else (part.error if part.error and not part.result else part.result)
            )
            steps.append(
                {
                    "type": "code_execution_result",
                    "call_id": call_id,
                    "result": result_text,
                    "is_error": bool(part.error) and not cleared,
                }
            )
        return steps

    return []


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
                    warn_once(
                        logger,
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
    return {"type": "user_input", "content": items} if items else None


def _convert_assistant_message(message: ChatMessageAssistant) -> list[dict[str, Any]]:
    """Convert a `ChatMessageAssistant` into ordered Interactions steps.

    Preserves exact interleaving of thoughts, text/media, server tools, and
    function calls via inline `GEMINI_FUNCTION_CALL_ID_KEY` anchors. Unsigned
    function calls are replayed without fabricating placeholder signatures.
    """
    assistant_steps: list[dict[str, Any]] = []
    pending_model_content: list[dict[str, Any]] = []
    emitted_tool_calls: set[int] = set()
    last_emitted_sig: str | None = None

    computer_calls = gemini_computer_calls(message)
    shared_ids = gemini_shared_call_ids(message)

    def _flush_model_output() -> None:
        if pending_model_content:
            assistant_steps.append(
                {"type": "model_output", "content": list(pending_model_content)}
            )
            pending_model_content.clear()

    content_items: Sequence[Content]
    if isinstance(message.content, str):
        content_items = (
            [ContentText(text=message.content)] if message.content != "" else []
        )
    else:
        content_items = gemini_anchors_with_functions(message) or message.content

    for part in content_items:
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
                    last_emitted_sig = None
                    continue

                # Restore the call's preceding thought signature if compaction
                # removed the standalone thought block, or if replaying a
                # GenerateContent call anchor that holds the signature directly.
                saved_thought_sig = (
                    internal.get(INTERACTIONS_CALL_THOUGHT_SIG_KEY)
                    if internal is not None
                    else None
                )
                thought_sig = (
                    saved_thought_sig
                    if isinstance(saved_thought_sig, str) and saved_thought_sig
                    else (part.reasoning if part.redacted and part.reasoning else None)
                )
                if (
                    thought_sig
                    and tool_call.id not in shared_ids
                    and thought_sig != last_emitted_sig
                ):
                    assistant_steps.append(
                        {"type": "thought", "signature": thought_sig}
                    )
                    last_emitted_sig = thought_sig

                call_sig = (
                    part.signature
                    if isinstance(part.signature, str)
                    and part.signature
                    and tool_call.id not in shared_ids
                    else None
                )
                assistant_steps.append(
                    _function_call_step_dict(
                        tool_call, computer_calls, signature=call_sig
                    )
                )
                emitted_tool_calls.add(id(tool_call))
                continue

            thought_step = _extract_thought_step(part, message)
            if thought_step is not None:
                _flush_model_output()
                assistant_steps.append(thought_step)
                if "signature" in thought_step:
                    last_emitted_sig = thought_step["signature"]
        elif isinstance(part, ContentToolUse):
            _flush_model_output()
            last_emitted_sig = None
            assistant_steps.extend(_replay_server_tool_use_steps(part))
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
        assistant_steps.append(_function_call_step_dict(tool_call, computer_calls))
        emitted_tool_calls.add(id(tool_call))

    return assistant_steps


def _convert_tool_message(
    message: ChatMessageTool,
    *,
    computer_action: str | None,
) -> dict[str, Any]:
    """Convert a `ChatMessageTool` directly to a `function_result` step dict.

    All multimodal blocks (`image`, `document`, `audio`, `video`) are embedded
    directly inside `function_result.result` as `FunctionResultSubcontent`,
    preserving per-call attribution across both text and error responses.
    """
    call_id = message.tool_call_id or ""
    is_error = message.error is not None

    media_items: list[dict[str, Any]] = []
    text_parts: list[str] = []
    if isinstance(message.content, list):
        for part in message.content:
            if isinstance(part, ContentText):
                if part.text != "":
                    text_parts.append(part.text)
            elif isinstance(
                part, (ContentImage, ContentAudio, ContentVideo, ContentDocument)
            ):
                media_items.append(_media_content_to_dict(part))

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
        if media_items:
            result: Any = [
                {
                    "type": "text",
                    "text": json.dumps(
                        computer_payload, ensure_ascii=False, separators=(",", ":")
                    ),
                },
                *media_items,
            ]
        else:
            result = computer_payload
    else:
        name = message.function or None
        if message.error is not None:
            err_text = message.error.message or "\n".join(text_parts) or message.text
            if media_items:
                result = (
                    [{"type": "text", "text": err_text}, *media_items]
                    if err_text
                    else list(media_items)
                )
            else:
                result = err_text
        elif isinstance(message.content, str):
            result = message.content
        elif media_items:
            result = [{"type": "text", "text": t} for t in text_parts] + media_items
        else:
            result = "\n".join(text_parts)

    step: dict[str, Any] = {
        "type": "function_result",
        "call_id": call_id,
        "result": result,
        "is_error": is_error,
    }
    if name:
        step["name"] = name
    return step


def _merge_safety_ack_into_list_result(
    items: list[Any], *, is_error: bool
) -> list[Any]:
    """Merge `safety_acknowledgement: 'true'` into a list `function_result.result`."""
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("safety_acknowledgement") == "true":
                return items
            merged_obj = {**parsed, "safety_acknowledgement": "true"}
        else:
            payload_key = "error" if is_error else "output"
            merged_obj = {payload_key: raw_text, "safety_acknowledgement": "true"}
        updated = list(items)
        updated[idx] = {
            **item,
            "text": json.dumps(merged_obj, ensure_ascii=False, separators=(",", ":")),
        }
        return updated

    ack_block = {
        "type": "text",
        "text": json.dumps(
            {"safety_acknowledgement": "true"},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }
    return [ack_block, *items]


def _seed_safety_calls_from_assistant(
    message: ChatMessageAssistant,
) -> list[dict[str, Any]]:
    """Extract calls requiring `safety_acknowledgement` from a sliced-out assistant turn."""
    flagged_ids: set[str] = set()
    if isinstance(message.content, list):
        for part in message.content:
            if isinstance(part, ContentReasoning) and isinstance(part.internal, dict):
                cid = part.internal.get(GEMINI_FUNCTION_CALL_ID_KEY)
                if (
                    isinstance(cid, str)
                    and part.internal.get(INTERACTIONS_SAFETY_DECISION_KEY) is True
                ):
                    flagged_ids.add(cid)
    seeded: list[dict[str, Any]] = []
    for tc in message.tool_calls or []:
        has_sd = (
            isinstance(tc.arguments, Mapping) and "safety_decision" in tc.arguments
        ) or tc.id in flagged_ids
        if has_sd:
            seeded.append(
                {
                    "type": "function_call",
                    "id": tc.id,
                    "name": tc.function,
                    "arguments": {"safety_decision": True},
                }
            )
    return seeded


def _acknowledge_safety_decisions_in_steps(
    steps: list[dict[str, Any]],
    *,
    initial_unanswered: Sequence[dict[str, Any]] = (),
) -> None:
    """Ensure replayed tool results acknowledge prior `safety_decision` calls."""
    unanswered: list[dict[str, Any]] = list(initial_unanswered)
    in_model_turn = False
    for step in steps:
        step_type = step.get("type")
        if step_type in ("user_input", "function_result"):
            in_model_turn = False
            if step_type != "function_result":
                continue
            call_id = step.get("call_id")
            name = step.get("name")
            call = next(
                (c for c in unanswered if call_id and c.get("id") == call_id), None
            ) or next((c for c in unanswered if name and c.get("name") == name), None)
            if call is None:
                continue
            unanswered.remove(call)
            args = call.get("arguments")
            if not (isinstance(args, dict) and "safety_decision" in args):
                continue
            res = step.get("result")
            is_err = bool(step.get("is_error"))
            if isinstance(res, str):
                payload_key = "error" if is_err else "output"
                step["result"] = {payload_key: res, "safety_acknowledgement": "true"}
            elif isinstance(res, dict):
                if "safety_acknowledgement" not in res:
                    step["result"] = {**res, "safety_acknowledgement": "true"}
            elif isinstance(res, list):
                step["result"] = _merge_safety_ack_into_list_result(
                    res, is_error=is_err
                )
        else:
            if not in_model_turn:
                unanswered.clear()
                in_model_turn = True
            if step_type == "function_call":
                unanswered.append(step)


def interactions_input_steps(
    messages: list[ChatMessage],
    model_info: InteractionsModelInfo | None = None,
    previous_interaction_id: str | None = None,
    *,
    resumed_from_index: int | None = None,
) -> InteractionsInputSteps:
    """Convert Inspect `ChatMessage[]` to Interactions `steps` and `system_instruction`."""
    del model_info  # Conversion is identical across Gemini API and Vertex AI.
    system_instruction = _convert_system_messages(messages)
    computer_actions = _compute_computer_result_actions(messages)

    start_index = 0
    slice_anchor_index = resumed_from_index
    if slice_anchor_index is None and previous_interaction_id:
        chain_slice = resolve_stateful_chain(
            messages, explicit_previous_interaction_id=previous_interaction_id
        )
        slice_anchor_index = chain_slice.resumed_from_index
    if slice_anchor_index is not None:
        start_index = slice_anchor_index + 1

    initial_unanswered: list[dict[str, Any]] = []
    if (
        slice_anchor_index is not None
        and 0 <= slice_anchor_index < len(messages)
        and isinstance(messages[slice_anchor_index], ChatMessageAssistant)
    ):
        anchor_msg = messages[slice_anchor_index]
        assert isinstance(anchor_msg, ChatMessageAssistant)
        initial_unanswered = _seed_safety_calls_from_assistant(anchor_msg)

    # Also track flagged safety_decision anchors on full-history assistant turns.
    steps: list[dict[str, Any]] = []
    for idx in range(start_index, len(messages)):
        message = messages[idx]
        if isinstance(message, ChatMessageSystem):
            continue
        if isinstance(message, ChatMessageUser):
            user_step = _convert_user_message(message)
            if user_step is not None:
                steps.append(user_step)
        elif isinstance(message, ChatMessageAssistant):
            msg_steps = _convert_assistant_message(message)
            safety_calls = {
                c["id"]
                for c in _seed_safety_calls_from_assistant(message)
                if c.get("id")
            }
            if safety_calls:
                # Reconcile safety_acknowledgement on the following tool steps without
                # mutating the wire `function_call.arguments` sent to the server.
                tagged_steps = [
                    {**s, "_has_safety_decision": True}
                    if s.get("type") == "function_call" and s.get("id") in safety_calls
                    else s
                    for s in msg_steps
                ]
                steps.extend(tagged_steps)
            else:
                steps.extend(msg_steps)
        elif isinstance(message, ChatMessageTool):
            steps.append(
                _convert_tool_message(message, computer_action=computer_actions[idx])
            )

    # Temporarily surface anchor-flagged safety_decision markers, then strip markers.
    synthetic_calls: list[tuple[dict[str, Any], bool]] = []
    for step in steps:
        if step.pop("_has_safety_decision", False):
            args = step.get("arguments")
            if isinstance(args, dict) and "safety_decision" not in args:
                step["arguments"] = {**args, "safety_decision": True}
                synthetic_calls.append((step, True))

    _acknowledge_safety_decisions_in_steps(steps, initial_unanswered=initial_unanswered)

    for step, added in synthetic_calls:
        if added and isinstance(step.get("arguments"), dict):
            step["arguments"] = {
                k: v for k, v in step["arguments"].items() if k != "safety_decision"
            }

    return InteractionsInputSteps(steps=steps, system_instruction=system_instruction)


# ---------------------------------------------------------------------------
# Tools & tool_choice Conversion
# ---------------------------------------------------------------------------


def _google_search_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert an Inspect `web_search` / `google_search` `ToolInfo` to wire dict."""
    wire: dict[str, Any] = {"type": "google_search"}
    options = tool.options if isinstance(tool.options, Mapping) else {}
    gemini_opts = options.get("gemini")
    src: Mapping[str, Any] = (
        gemini_opts if isinstance(gemini_opts, Mapping) else options
    )
    search_types = src.get("search_types")
    if isinstance(search_types, Sequence) and not isinstance(search_types, str):
        wire["search_types"] = [str(st) for st in search_types]
    if isinstance(gemini_opts, Mapping):
        unsupported = sorted(k for k in gemini_opts if k != "search_types")
        if unsupported:
            warn_once(
                logger,
                f"Interactions API google_search does not support options "
                f"{unsupported}; omitting them.",
            )
    return wire


def _computer_use_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert an Inspect `computer` / `computer_use` `ToolInfo` to wire dict."""
    options = tool.options if isinstance(tool.options, Mapping) else {}
    cu_opts = options.get("computer_use")
    src: Mapping[str, Any] = cu_opts if isinstance(cu_opts, Mapping) else options

    wire: dict[str, Any] = {"type": "computer_use"}
    env = src.get("environment")
    if isinstance(env, str) and env.strip():
        wire["environment"] = env.strip().lower().removeprefix("environment_")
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
    """Convert an Inspect MCP server `ToolInfo` to Interactions `mcp_server` dict."""
    if is_mcp_server_tool(tool):
        cfg = mcp_server_config(tool)
        wire: dict[str, Any] = {
            "type": "mcp_server",
            "name": cfg.name,
            "url": cfg.url,
        }
        if cfg.headers:
            for k, v in cfg.headers.items():
                if str(v) == REDACTED:
                    raise ValueError(
                        f"Refusing to send redacted MCP header '{k}' (replaying logged "
                        "tool definition without original credentials)."
                    )
            wire["headers"] = dict(cfg.headers)
        if isinstance(cfg.tools, list):
            wire["allowed_tools"] = [{"mode": "auto", "tools": list(cfg.tools)}]
        return wire

    options = tool.options if isinstance(tool.options, Mapping) else {}
    mcp_opts = options.get("mcp_server")
    src: Mapping[str, Any] = mcp_opts if isinstance(mcp_opts, Mapping) else options
    wire = {"type": "mcp_server"}
    if isinstance(src.get("name"), str):
        wire["name"] = src["name"]
    if isinstance(src.get("url"), str):
        wire["url"] = src["url"]
    if isinstance(src.get("headers"), Mapping) and src["headers"]:
        raise ValueError(
            "Raw dict mcp_server tool options cannot include 'headers' because "
            "ToolInfo serialization would expose them in eval logs; construct "
            "authenticated remote MCP tools with mcp_server_http() or "
            "mcp_server_sse() instead."
        )
    allowed_tools = src.get("allowed_tools")
    if isinstance(allowed_tools, Sequence) and not isinstance(allowed_tools, str):
        wire["allowed_tools"] = serialize_interactions_obj(list(allowed_tools))
    if isinstance(src.get("defer_loading"), bool):
        wire["defer_loading"] = src["defer_loading"]
    return wire


def _file_search_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert a `file_search` `ToolInfo` to wire dict."""
    options = tool.options if isinstance(tool.options, Mapping) else {}
    fs_opts = options.get("file_search")
    src: Mapping[str, Any] = fs_opts if isinstance(fs_opts, Mapping) else options
    wire: dict[str, Any] = {"type": "file_search"}
    stores = src.get("file_search_store_names")
    if isinstance(stores, Sequence) and not isinstance(stores, str):
        wire["file_search_store_names"] = [str(s) for s in stores]
    if _is_int(src.get("top_k")):
        wire["top_k"] = int(src["top_k"])
    if isinstance(src.get("metadata_filter"), str):
        wire["metadata_filter"] = src["metadata_filter"]
    return wire


def _google_maps_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    """Convert a `google_maps` `ToolInfo` to wire dict."""
    options = tool.options if isinstance(tool.options, Mapping) else {}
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
        if (
            tool.name == "web_search"
            and "gemini" in options
            and supports_builtin_gemini
        ) or (tool.name == "google_search" and opt_type == "google_search"):
            return _google_search_wire_tool(tool)

        providers = options.get("providers")
        if (
            tool.name == "code_execution"
            and isinstance(providers, Mapping)
            and "google" in providers
            and supports_builtin_gemini
        ) or (tool.name == "code_execution" and opt_type == "code_execution"):
            return {"type": "code_execution"}

        if (
            (
                is_computer_tool_info(tool)
                and maybe_computer_use_tool(model_info.model_family(), tool) is not None
            )
            or opt_type == "computer_use"
            or "computer_use" in options
        ):
            return _computer_use_wire_tool(tool)

        if (
            is_mcp_server_tool(tool)
            or opt_type == "mcp_server"
            or "mcp_server" in options
        ):
            return _mcp_server_wire_tool(tool)

        if supports_builtin_gemini and (
            opt_type == "url_context" or "url_context" in options
        ):
            return {"type": "url_context"}

        if supports_builtin_gemini and (
            opt_type == "file_search" or "file_search" in options
        ):
            return _file_search_wire_tool(tool)

        if supports_builtin_gemini and (
            opt_type == "google_maps" or "google_maps" in options
        ):
            return _google_maps_wire_tool(tool)

    # Client function declaration: preserve full JSON Schema and omit `parameters`
    # on zero-argument functions to match `google.py` token-for-token.
    fn_tool: dict[str, Any] = {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
    }
    if tool.parameters.properties:
        fn_tool["parameters"] = json_schema_dump(tool.parameters)
    return fn_tool


def interactions_tools(
    tools: list[ToolInfo],
    model_info: InteractionsModelInfo,
    config: GenerateConfig | None = None,
) -> list[dict[str, Any]]:
    """Convert Inspect `ToolInfo[]` to Interactions wire tool declarations."""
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

    Matches `google.py`: omits `tool_choice` when only server-side built-in tools
    are configured, and uses `"validated"` under `"auto"` only when client
    functions are paired with `google_search` or `code_execution`.
    """
    if not wire_tools:
        return None
    has_function = any(t.get("type") == "function" for t in wire_tools)
    if not has_function:
        return None
    if isinstance(tool_choice, ToolFunction):
        return {"allowed_tools": {"mode": "any", "tools": [tool_choice.name]}}
    if tool_choice == "any":
        return "any"
    if tool_choice == "none":
        return "none"
    has_validated_native = any(
        t.get("type") in _VALIDATED_COMBO_TOOL_TYPES for t in wire_tools
    )
    if has_validated_native:
        return "validated"
    return "auto"


# ---------------------------------------------------------------------------
# GenerateConfig, ResponseFormat & SafetySetting Conversion
# ---------------------------------------------------------------------------


def _supports_minimal_on_interactions(model_info: InteractionsModelInfo) -> bool:
    """Return True when the model accepts `thinking_level='minimal'` on Interactions."""
    if model_info.supports_minimal_thinking():
        return True
    # Gemini 2.5 Flash / Flash-Lite map `minimal` natively on Interactions.
    return model_info.is_gemini_2_5() and "flash" in model_info.model_family().lower()


def _resolve_thinking_level(
    effort: str,
    model_info: InteractionsModelInfo,
) -> Literal["minimal", "low", "medium", "high", "xhigh"] | None:
    """Resolve Interactions `thinking_level` via shared `_google_reasoning` helpers."""
    if effort == "none":
        if model_info.is_gemini_thinking_only():
            warn_once(
                logger,
                f"Thinking cannot be disabled for model {model_info.service_model_name()}.",
            )
        else:
            warn_once(
                logger,
                f"Interactions API does not support disabling thinking "
                f"(reasoning_effort='none') for model {model_info.service_model_name()}; "
                "omitting thinking_level.",
            )
        return None
    if effort in ("xhigh", "max"):
        return "xhigh" if model_info.supports_xhigh_thinking() else "high"
    if effort == "minimal":
        if _supports_minimal_on_interactions(model_info):
            return "minimal"
        warn_once(
            logger,
            f"Model {model_info.service_model_name()} does not support minimal "
            "thinking; using low instead.",
        )
        return "low"
    return gemini_thinking_level(effort, model_info.model_family())


def _build_image_response_format(config: GenerateConfig) -> dict[str, Any] | None:
    """Build an Interactions `ImageResponseFormat` dict when image output is requested."""
    if not config.modalities:
        return None
    if not has_image_output(config.modalities):
        from inspect_ai._util.error import PrerequisiteError

        raise PrerequisiteError(
            f"Unsupported modalities for Google: {config.modalities}"
        )
    img_format: dict[str, Any] = {"type": "image"}
    img_cfg = image_output_config(config.modalities)
    if img_cfg is not None and isinstance(img_cfg.options, Mapping):
        raw_opts = cast(Mapping[str, Any], img_cfg.options)
        google_opts = raw_opts.get("google")
        src: Mapping[str, Any] = (
            google_opts if isinstance(google_opts, Mapping) else raw_opts
        )
        for raw_key, wire_key in _IMAGE_FORMAT_OPTION_KEYS.items():
            val = src.get(raw_key)
            if isinstance(val, str) and val:
                img_format[wire_key] = val
    return img_format


def interactions_generation_config(
    config: GenerateConfig,
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    model_info: InteractionsModelInfo,
    *,
    wire_tools: Sequence[dict[str, Any]] | None = None,
) -> InteractionsConfigParams:
    """Convert Inspect `GenerateConfig` to `(generation_config, response_format)`."""
    generation_config: dict[str, Any] = {}
    supports_thinking = model_info.is_gemini() and model_info.is_gemini_thinking()

    if config.reasoning_tokens is not None:
        warn_once(
            logger,
            "Interactions API does not support reasoning_tokens / thinking_budget; "
            "omitting reasoning_tokens. Use reasoning_effort instead.",
        )

    if config.reasoning_effort is not None:
        if supports_thinking:
            level = _resolve_thinking_level(config.reasoning_effort, model_info)
            if level is not None:
                generation_config["thinking_level"] = level
        else:
            warn_once(
                logger,
                f"Model {model_info.service_model_name()} does not support "
                "thinking_level; omitting reasoning_effort.",
            )

    # Enable readable thought summaries by default on thinking models to match
    # GenerateContent (`include_thoughts=True`) and OpenAI Responses (`summary='auto'`).
    if supports_thinking:
        if config.reasoning_summary == "none" or (
            config.reasoning_summary is None
            and config.reasoning_effort == "none"
            and not model_info.is_gemini_thinking_only()
        ):
            generation_config["thinking_summaries"] = "none"
        else:
            generation_config["thinking_summaries"] = "auto"
    elif config.reasoning_summary is not None:
        warn_once(
            logger,
            f"Model {model_info.service_model_name()} does not support "
            "thinking_summaries; omitting reasoning_summary.",
        )

    # Sampling and output limits: pass through verbatim so the server validates ranges.
    if config.max_tokens is not None:
        generation_config["max_output_tokens"] = config.max_tokens
    if config.stop_seqs:
        generation_config["stop_sequences"] = list(config.stop_seqs)
    if config.seed is not None:
        generation_config["seed"] = config.seed
    if config.temperature is not None:
        generation_config["temperature"] = config.temperature
    if config.top_p is not None:
        generation_config["top_p"] = config.top_p

    # Warn once on GenerateConfig fields absent from the Interactions API schema.
    for param_name, is_set in (
        ("top_k", config.top_k is not None),
        ("frequency_penalty", config.frequency_penalty is not None),
        ("presence_penalty", config.presence_penalty is not None),
        ("logit_bias", config.logit_bias is not None),
        ("logprobs", config.logprobs is not None),
        ("top_logprobs", config.top_logprobs is not None),
        ("num_choices", config.num_choices is not None and config.num_choices > 1),
    ):
        if is_set:
            warn_once(
                logger,
                f"Interactions API does not support '{param_name}'; omitting '{param_name}'.",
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

    # Polymorphic response_format (text JSON schema and/or text + image output).
    img_format = _build_image_response_format(config)
    text_schema_format: dict[str, Any] | None = None
    if config.response_schema is not None:
        text_schema_format = {
            "type": "text",
            "mime_type": "application/json",
            "schema": json_schema_dump(config.response_schema.json_schema),
        }

    response_format: dict[str, Any] | list[dict[str, Any]] | None
    if img_format is not None:
        # Include text + image modalities together, matching `google.py`.
        text_entry = (
            text_schema_format if text_schema_format is not None else {"type": "text"}
        )
        response_format = [text_entry, img_format]
    elif text_schema_format is not None:
        response_format = text_schema_format
    else:
        response_format = None

    return InteractionsConfigParams(
        generation_config=generation_config,
        response_format=response_format,
    )


_THRESHOLD_SHORTHANDS: dict[str, str] = {
    "none": "block_none",
    "block_none": "block_none",
    "off": "off",
    "only_high": "block_only_high",
    "high": "block_only_high",
    "block_only_high": "block_only_high",
    "medium_and_above": "block_medium_and_above",
    "medium": "block_medium_and_above",
    "block_medium_and_above": "block_medium_and_above",
    "low_and_above": "block_low_and_above",
    "low": "block_low_and_above",
    "block_low_and_above": "block_low_and_above",
}


def normalize_interactions_safety_category(raw: HarmCategory | str) -> str | None:
    """Normalize a harm category string or enum to lowercase wire `type`."""
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower().removeprefix("harm_category_")
    if not norm or norm == "unspecified":
        return None
    return norm


def normalize_interactions_safety_threshold(
    raw: HarmBlockThreshold | str,
) -> str | None:
    """Normalize a harm threshold string or enum without backend rewriting."""
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower().removeprefix("harm_block_threshold_")
    if not norm or norm == "unspecified":
        return None
    return _THRESHOLD_SHORTHANDS.get(norm, norm)


def _normalize_harm_method(raw: Any) -> str | None:
    """Normalize optional `HarmBlockMethod` or string to lowercase `method`."""
    if raw is None or _is_unset(raw):
        return None
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower().removeprefix("harm_block_method_")
    if not norm or norm == "unspecified":
        return None
    return norm


def interactions_safety_settings(
    safety_settings: Sequence[SafetySettingDict | SafetySetting | Mapping[str, Any]]
    | Mapping[HarmCategory | str, HarmBlockThreshold | str]
    | None,
) -> list[dict[str, Any]]:
    """Convert safety settings to Interactions wire dicts identically on all backends.

    Forwards every non-unspecified category, threshold (including `block_none`
    and `off`), and method verbatim in lowercase without filtering or rewriting,
    and deduplicates repeated categories with the latest entry winning.
    """
    if not safety_settings:
        return []

    by_type: dict[str, dict[str, Any]] = {}

    if isinstance(safety_settings, Mapping):
        for raw_cat, raw_thresh in safety_settings.items():
            cat = normalize_interactions_safety_category(raw_cat)
            thresh = normalize_interactions_safety_threshold(raw_thresh)
            if cat is None or thresh is None:
                continue
            by_type[cat] = {"type": cat, "threshold": thresh}
        return list(by_type.values())

    for entry in safety_settings:
        raw_cat_val = _attr_or_key(entry, "category") or _attr_or_key(entry, "type")
        raw_thresh_val = _attr_or_key(entry, "threshold")
        if not isinstance(raw_cat_val, (HarmCategory, str)) or not isinstance(
            raw_thresh_val, (HarmBlockThreshold, str)
        ):
            continue
        cat = normalize_interactions_safety_category(raw_cat_val)
        thresh = normalize_interactions_safety_threshold(raw_thresh_val)
        if cat is None or thresh is None:
            continue
        wire: dict[str, Any] = {"type": cat, "threshold": thresh}
        method = _normalize_harm_method(_attr_or_key(entry, "method"))
        if method is not None:
            wire["method"] = method
        by_type[cat] = wire

    return list(by_type.values())


# ---------------------------------------------------------------------------
# UTF-8 Byte Offsets & Citations
# ---------------------------------------------------------------------------


def utf8_byte_offset_to_char_offset(text: str, byte_offset: int) -> int:
    """Convert a UTF-8 byte offset in `text` to a Python `str` character index."""
    if byte_offset <= 0 or not text:
        return 0
    encoded = text.encode("utf-8")
    if byte_offset >= len(encoded):
        return len(text)
    idx = byte_offset
    while idx > 0 and (encoded[idx] & 0xC0) == 0x80:
        idx -= 1
    return len(encoded[:idx].decode("utf-8"))


def _shift_citation(citation: Citation, char_offset: int) -> Citation:
    """Shift a citation's `cited_text` span by `char_offset` when merging text."""
    if char_offset <= 0:
        return citation
    cited = getattr(citation, "cited_text", None)
    if isinstance(cited, tuple) and len(cited) == 2:
        return citation.model_copy(
            update={"cited_text": (cited[0] + char_offset, cited[1] + char_offset)}
        )
    return citation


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
        if _is_int(raw_end):
            start_byte: int | None = (
                0
                if raw_start is None
                else (int(raw_start) if _is_int(raw_start) else None)
            )
            if start_byte is not None:
                char_start = utf8_byte_offset_to_char_offset(text, start_byte)
                char_end = utf8_byte_offset_to_char_offset(text, int(raw_end))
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
            if _is_int(page_number):
                zero_based = max(int(page_number) - 1, 0)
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
            if _is_int(page_number):
                internal["page_number"] = int(page_number)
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

    return citations or None


# ---------------------------------------------------------------------------
# Usage, StopReason, StopDetails & Output Parsing
# ---------------------------------------------------------------------------


def _optional_int(obj: Any, field: str) -> int | None:
    """Read an optional non-bool integer field, returning None if unset."""
    val = _attr_or_key(obj, field)
    return int(val) if _is_int(val) else None


def _int_or_zero(obj: Any, field: str) -> int:
    """Read an optional non-negative integer field, coalescing missing to 0."""
    val = _optional_int(obj, field)
    return max(val, 0) if val is not None else 0


def interactions_usage_input_context_tokens(usage: Any) -> int | None:
    """Return total prompt context tokens (`total_input_tokens + total_tool_use_tokens`)."""
    if usage is None or _is_unset(usage):
        return None
    init_in = _optional_int(usage, "initial_input_tokens")
    tot_in = _optional_int(usage, "total_input_tokens")
    tool_in = _optional_int(usage, "total_tool_use_tokens")
    base_in = init_in if init_in is not None else tot_in
    if base_in is None and tool_in is None:
        return None
    return max(base_in or 0, 0) + max(tool_in or 0, 0)


def interactions_usage_to_model_usage(usage: Any) -> ModelUsage | None:
    """Convert Interactions `Usage` to Inspect `ModelUsage` (matching `google.py`).

    - `total_input_tokens` includes `total_cached_tokens`
    - `total_tool_use_tokens` is reported outside `total_input_tokens`
    - `total_output_tokens` excludes `total_thought_tokens`
    Returns `None` when `usage` is missing or contains no integer token counts.
    """
    if usage is None or _is_unset(usage):
        return None
    if all(_optional_int(usage, f) is None for f in _USAGE_TOKEN_FIELDS):
        return None

    total_input = _int_or_zero(usage, "total_input_tokens")
    total_cached = _int_or_zero(usage, "total_cached_tokens")
    total_tool_use = _int_or_zero(usage, "total_tool_use_tokens")
    total_output = _int_or_zero(usage, "total_output_tokens")
    total_thought = _int_or_zero(usage, "total_thought_tokens")

    input_tokens = max(total_input - total_cached, 0) + total_tool_use
    output_tokens = total_output + total_thought
    explicit_total = _optional_int(usage, "total_tokens")
    total_tokens = (
        max(explicit_total, 0)
        if explicit_total is not None
        else input_tokens + total_cached + output_tokens
    )

    return ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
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
    has_max_tokens_error: bool = False,
) -> StopReason:
    """Map Interactions `status`, tool calls, and error codes to Inspect `StopReason`."""
    safety_err = has_safety_error
    context_err = has_context_length_error
    max_tok_err = has_max_tokens_error

    if errors:
        for err in errors:
            code, msg = _error_code_and_message(err)
            if is_interactions_blocked_error(code, msg):
                safety_err = True
            elif is_interactions_context_overflow(code, msg):
                context_err = True
            elif is_interactions_max_tokens_error(code):
                max_tok_err = True

    if safety_err:
        return "content_filter"
    if context_err:
        return "model_length"
    if max_tok_err:
        return "max_tokens"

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
                if is_interactions_blocked_error(code, msg):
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
    """Convert an Interactions output media item to Inspect `Content`."""
    item_type = _as_str(_attr_or_key(item, "type"))
    data = _as_str(_attr_or_key(item, "data"))
    uri = _as_str(_attr_or_key(item, "uri"))
    mime_type = _as_str(_attr_or_key(item, "mime_type"))

    if item_type == "image":
        src = as_data_uri(mime_type or "image/png", data) if data else uri
        return ContentImage(image=src) if src else None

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


def _summarize_wire_for_display(value: Any) -> Any:
    """Replace inline base64 media payloads in server-tool display strings."""
    if isinstance(value, dict):
        if (
            value.get("type") in _MEDIA_TYPES
            and isinstance(value.get("data"), str)
            and value["data"]
        ):
            return {
                k: (BASE_64_DATA_REMOVED if k == "data" else v)
                for k, v in value.items()
            }
        return {k: _summarize_wire_for_display(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_summarize_wire_for_display(item) for item in value]
    return value


def _stringify_wire_value(value: Any) -> str:
    """Format a wire arguments/result value for `ContentToolUse` (without raw base64)."""
    serialized = serialize_interactions_obj(value)
    if serialized is None:
        return ""
    if isinstance(serialized, str):
        return serialized
    return json.dumps(_summarize_wire_for_display(serialized), ensure_ascii=False)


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
                    result_str = json.dumps(
                        _summarize_wire_for_display(rest), ensure_ascii=False
                    )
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


def _is_continued_interaction(interaction: Any) -> bool:
    """Return True if `interaction` merged more than one continuation hop."""
    cont_ids = _attr_or_key(interaction, "continuation_ids")
    return (
        isinstance(cont_ids, Sequence)
        and not isinstance(cont_ids, str)
        and len(cont_ids) > 1
    )


def _append_text_block(
    content_blocks: list[Content],
    text: str,
    citations: list[Citation] | None,
    *,
    merge_adjacent: bool,
) -> None:
    """Append a `ContentText`, merging seamlessly into an adjacent text on continuation."""
    if (
        merge_adjacent
        and content_blocks
        and isinstance(content_blocks[-1], ContentText)
    ):
        prev = content_blocks[-1]
        offset = len(prev.text)
        merged_text = prev.text + text
        merged_citations: list[Citation] | None = (
            list(prev.citations) if prev.citations else None
        )
        if citations:
            shifted = [_shift_citation(c, offset) for c in citations]
            merged_citations = (
                [*merged_citations, *shifted] if merged_citations else shifted
            )
        content_blocks[-1] = ContentText(text=merged_text, citations=merged_citations)
        return
    content_blocks.append(ContentText(text=text, citations=citations))


def interactions_chat_choices(
    interaction: Any,
    model_name: str,
    *,
    computer_use: bool = False,
    tools: list[ToolInfo] | None = None,
    is_stored: bool = False,
    prior_messages: Sequence[ChatMessage] | None = None,
    chain_scope: str | None = None,
    merge_continued_text: bool = False,
) -> list[ChatCompletionChoice]:
    """Parse `interaction.steps` into Inspect `[ChatCompletionChoice]`."""
    raw_steps = _attr_or_key(interaction, "steps")
    steps: list[Any] = (
        list(raw_steps)
        if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, str)
        else []
    )
    merge_text = merge_continued_text or _is_continued_interaction(interaction)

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
    pending_thought_sig: str | None = None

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
                pending_thought_sig = signature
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
                            _append_text_block(
                                content_blocks,
                                text,
                                citations,
                                merge_adjacent=merge_text,
                            )
                    else:
                        media_content = _output_media_to_content(item)
                        if media_content is not None:
                            content_blocks.append(media_content)

        elif step_type == "function_call":
            fn_name = _as_str(_attr_or_key(step, "name")) or ""
            wire_call_id = _as_str(_attr_or_key(step, "id")) or ""
            call_id = wire_call_id or f"{fn_name or 'call'}_{uuid()}"
            call_sig = _as_str(_attr_or_key(step, "signature"))
            raw_malformed = (
                step.get(RAW_TOOL_ARGUMENTS_KEY) if isinstance(step, Mapping) else None
            )

            has_safety_decision = False
            if isinstance(raw_malformed, str):
                tc = parse_tool_call(call_id, fn_name, raw_malformed, tools)
                cleaned_args: dict[str, Any] = dict(tc.arguments)
            else:
                serialized_args = serialize_interactions_obj(
                    _attr_or_key(step, "arguments")
                )
                if isinstance(serialized_args, str):
                    tc = parse_tool_call(call_id, fn_name, serialized_args, tools)
                    has_safety_decision = "safety_decision" in tc.arguments
                    cleaned_args = {
                        k: v for k, v in tc.arguments.items() if k != "safety_decision"
                    }
                    if has_safety_decision:
                        tc = ToolCall(
                            id=tc.id,
                            function=tc.function,
                            arguments=cleaned_args,
                            type=tc.type,
                            parse_error=tc.parse_error,
                            view=tc.view,
                        )
                else:
                    args = serialized_args if isinstance(serialized_args, dict) else {}
                    has_safety_decision = "safety_decision" in args
                    cleaned_args = {
                        k: v for k, v in args.items() if k != "safety_decision"
                    }
                    tc = ToolCall(id=call_id, function=fn_name, arguments=cleaned_args)

            if (
                computer_use
                and fn_name in GEMINI_COMPUTER_ACTIONS
                and tc.parse_error is None
            ):
                tc = tool_call_from_gemini_computer_action(
                    FunctionCall(name=fn_name, args=cleaned_args),
                    call_id=call_id,
                )
                anchor_internal: dict[str, JsonValue] = {
                    GEMINI_FUNCTION_CALL_ID_KEY: tc.id,
                    GEMINI_FUNCTION_KEY: "computer",
                    GEMINI_COMPUTER_ACTION_KEY: fn_name,
                    GEMINI_COMPUTER_ARGS_KEY: cleaned_args,
                }
            else:
                anchor_internal = {
                    GEMINI_FUNCTION_CALL_ID_KEY: tc.id,
                    GEMINI_FUNCTION_KEY: fn_name,
                }

            # Attach the step's preceding thought signature to the first call
            # anchor so compaction clearing visible thoughts never strips the
            # signature required for next-turn tool replay; parallel sibling
            # calls stay unsigned at their exact step position.
            anchor_reasoning = ""
            if pending_thought_sig:
                anchor_internal[INTERACTIONS_CALL_THOUGHT_SIG_KEY] = pending_thought_sig
                anchor_reasoning = pending_thought_sig
                pending_thought_sig = None
            if has_safety_decision:
                anchor_internal[INTERACTIONS_SAFETY_DECISION_KEY] = True

            tool_calls.append(tc)
            content_blocks.append(
                ContentReasoning(
                    reasoning=anchor_reasoning,
                    signature=call_sig or None,
                    redacted=True,
                    internal=anchor_internal,
                )
            )

        elif step_type in _SERVER_TOOL_CALL_SPECS:
            pending_thought_sig = None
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
            pending_thought_sig = None
            consumed_result_indices.add(idx)
            spec = _SERVER_TOOL_RESULT_SPECS[step_type]
            content_blocks.append(_orphan_server_tool_use(step, spec))

    resolved_model = _as_str(_attr_or_key(interaction, "model")) or model_name
    interaction_id = _as_str(_attr_or_key(interaction, "id")) or None

    message = ChatMessageAssistant(
        content=content_blocks if content_blocks else "",
        tool_calls=tool_calls or None,
        model=resolved_model,
        source="generate",
    )
    norm_status = (_as_str(_attr_or_key(interaction, "status")) or "").strip().lower()
    is_chainable_status = norm_status in ("completed", "requires_action")
    if is_stored and is_chainable_status and interaction_id is not None:
        if prior_messages is not None:
            stamp_stored_interaction_message(
                message,
                interaction_id=interaction_id,
                prior_messages=prior_messages,
                chain_scope=chain_scope,
            )
        else:
            message.metadata = {INTERACTIONS_RESPONSE_ID_KEY: interaction_id}

    error_entries = _collect_interaction_error_entries(interaction)
    has_safety = any(
        is_interactions_blocked_error(code, msg) for code, msg in error_entries
    )
    has_context = any(
        is_interactions_context_overflow(code, msg) for code, msg in error_entries
    )
    has_max_tokens = any(
        is_interactions_max_tokens_error(code) for code, _ in error_entries
    )
    status = _as_str(_attr_or_key(interaction, "status"))
    stop_reason = interactions_status_to_stop_reason(
        status,
        has_tool_calls=bool(tool_calls),
        has_safety_error=has_safety,
        has_context_length_error=has_context,
        has_max_tokens_error=has_max_tokens,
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
    details = {
        k: v
        for k, v in serialized.items()
        if k not in _BASIC_USAGE_KEYS and v is not None
    }
    return details or None


def _build_interaction_metadata(
    interaction: Any,
    *,
    response_id: str | None,
) -> dict[str, Any] | None:
    """Build JSON-serializable `ModelOutput.metadata` from server-returned fields."""
    meta: dict[str, Any] = {}

    if response_id is not None:
        meta["interaction_id"] = response_id

    for str_field in (
        "status",
        "previous_interaction_id",
        "service_tier",
        "created",
        "updated",
    ):
        val = _as_str(_attr_or_key(interaction, str_field))
        if val:
            meta[str_field] = val

    continuation_ids = _attr_or_key(interaction, "continuation_ids")
    if isinstance(continuation_ids, Sequence) and not isinstance(continuation_ids, str):
        serialized_cont = serialize_interactions_obj(list(continuation_ids))
        if serialized_cont:
            meta["continuation_ids"] = serialized_cont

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
    computer_use: bool = False,
    tools: list[ToolInfo] | None = None,
    is_stored: bool = False,
    prior_messages: Sequence[ChatMessage] | None = None,
    chain_scope: str | None = None,
    is_continued: bool = False,
) -> ModelOutput:
    """Build a complete Inspect `ModelOutput` from an Interactions API response."""
    continued = is_continued or _is_continued_interaction(interaction)
    choices = interactions_chat_choices(
        interaction,
        model_name,
        computer_use=computer_use,
        tools=tools,
        is_stored=is_stored,
        prior_messages=prior_messages,
        chain_scope=chain_scope,
        merge_continued_text=continued,
    )
    raw_usage = _attr_or_key(interaction, "usage")
    usage = interactions_usage_to_model_usage(raw_usage)

    # Normalize missing or empty-string IDs (stream store=False) to None.
    raw_id = _as_str(_attr_or_key(interaction, "id"))
    response_id = raw_id if raw_id else None

    # Compute input context tokens consistently with `google.py`:
    # `total_input_tokens + total_tool_use_tokens` (using first hop on continuations).
    if first_hop_input_tokens is not None:
        input_context_tokens: int | None = first_hop_input_tokens
    elif continued:
        init_in = _optional_int(raw_usage, "initial_input_tokens")
        input_context_tokens = (
            init_in
            if init_in is not None
            else interactions_usage_input_context_tokens(raw_usage)
        )
    else:
        input_context_tokens = interactions_usage_input_context_tokens(raw_usage)

    resolved_model = _as_str(_attr_or_key(interaction, "model")) or model_name
    metadata = _build_interaction_metadata(interaction, response_id=response_id)

    output = ModelOutput(
        model=resolved_model,
        choices=choices,
        usage=usage,
        input_context_tokens=input_context_tokens,
        metadata=metadata,
        response_id=response_id,
    )

    # A continuation boundary can split output text or JSON mid-token; mirror
    # `google.py` by joining text parts directly without newline separators.
    if continued and choices and isinstance(choices[0].message.content, list):
        joined = "".join(
            c.text for c in choices[0].message.content if isinstance(c, ContentText)
        )
        if joined:
            output.completion = joined

    return output
