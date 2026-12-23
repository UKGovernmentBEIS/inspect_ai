"""Shared constants, error classifiers, and single-boundary serialization for Google Interactions."""

from __future__ import annotations

import base64
import functools
from collections.abc import Mapping
from enum import Enum
from typing import Any, Literal, NamedTuple, Protocol, TypeGuard

from pydantic import BaseModel as PydanticBaseModel
from pydantic import JsonValue

from inspect_ai._util.constants import BASE_64_DATA_REMOVED

INTERACTIONS_STEPS_KEY = "interactions_steps"
"""Key in `ContentToolUse.internal` storing raw server-tool steps for replay."""

INTERACTIONS_THOUGHT_KEY = "google_interactions_thought"
"""Key in `ContentReasoning.internal` marking native Interactions thought steps."""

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

_CONTEXT_OVERFLOW_PHRASES: tuple[str, ...] = (
    "maximum number of tokens",
    "input tokens exceed",
    "request payload size exceeds the limit",
    "prompt is too long",
)

_BLOCKED_MESSAGE_PREFIXES: tuple[str, ...] = (
    "the prompt is blocked due to ",
    "the response was blocked",
)

_GENERIC_BAD_REQUEST_CODES: frozenset[str] = frozenset(
    {"", "invalid_request", "invalid_argument", "failed_precondition", "400"}
)

_NON_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "invalid_request",
        "invalid_argument",
        "parameter_unknown",
        "model_not_found",
        "authentication",
        "unauthenticated",
        "permission_denied",
        "not_found",
        "already_exists",
        "failed_precondition",
        "out_of_range",
        "unimplemented",
        "cancelled",
        "canceled",
        "bad_request",
        "unexpected_tool_call",
        "no_image",
        "too_many_tool_calls",
        "agent_max_token_limit",
        "400",
        "401",
        "403",
        "404",
        "409",
        "422",
    }
)

_RATE_LIMIT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "rate_limit_exceeded",
        "quota_exceeded",
        "resource_exhausted",
        "too_many_requests",
        "429",
    }
)

_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "api_error",
        "service_unavailable",
        "deadline_exceeded",
        "aborted",
        "internal",
        "internal_error",
        "server_error",
        "unavailable",
        "stream_incomplete",
        "malformed_response",
        "malformed_function_call",
        "malformed_tool_call",
        "missing_thought_signature",
        "408",
        "500",
        "502",
        "503",
        "504",
        "529",
    }
)


class ErrorClassification(NamedTuple):
    """Retryability classification for a canonical Interactions error code."""

    retryable: bool
    rate_limit: bool


class GoogleInteractionsError(Exception):
    """Structured error surfaced by an Interactions API response or SSE stream."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool = False,
        rate_limit: bool = False,
        retry_after: float | None = None,
        status_code: int | None = None,
        interaction_id: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.rate_limit = rate_limit
        self.retry_after = retry_after
        self.status_code = status_code
        self.interaction_id = interaction_id
        self.body = body


def classify_interactions_error_code(
    code: str | None, message: str | None
) -> ErrorClassification:
    """Return `ErrorClassification(retryable, rate_limit)` for an Interactions code."""
    norm_code = (code or "").strip().lower()
    if is_convertible_interactions_error(code, message):
        return ErrorClassification(False, False)
    if norm_code in _NON_RETRYABLE_ERROR_CODES:
        return ErrorClassification(False, False)
    if norm_code in _RATE_LIMIT_ERROR_CODES:
        if is_zero_quota_error(message):
            return ErrorClassification(False, False)
        return ErrorClassification(True, True)
    if norm_code in _RETRYABLE_ERROR_CODES:
        if norm_code == "503" and "RESOURCE_EXHAUSTED" in (message or "").upper():
            return ErrorClassification(True, True)
        return ErrorClassification(True, False)
    return ErrorClassification(False, False)


def is_zero_quota_error(message: str | None) -> bool:
    """Return True for HTTP 429 quota errors whose configured limit is 0."""
    if not message:
        return False
    lower = message.lower()
    return "quota" in lower and "limit: 0" in lower


_FALLBACK_UNSET_SENTINEL = "__SPEAKEASY_UNSET__"

MEDIA_TYPES: frozenset[str] = frozenset({"image", "audio", "video", "document"})
INPUT_STEP_TYPES: frozenset[str] = frozenset({"user_input", "system_input"})

_MEDIA_WIRE_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "data",
        "mime_type",
        "uri",
        "resolution",
        "processing",
        "name",
        "channels",
        "sample_rate",
        "rate",
        "annotations",
    }
)


def is_output_step(step: Any) -> bool:
    """Return True for a step dict representing model/tool output rather than input."""
    return isinstance(step, Mapping) and step.get("type") not in INPUT_STEP_TYPES


InspectToolType = Literal["web_search", "mcp_call", "code_execution"]


class ServerToolSpec(NamedTuple):
    result_type: str
    tool_type: InspectToolType
    default_name: str


SERVER_TOOL_CALL_SPECS: dict[str, ServerToolSpec] = {
    "google_search_call": ServerToolSpec(
        "google_search_result", "web_search", "google_search"
    ),
    "code_execution_call": ServerToolSpec(
        "code_execution_result", "code_execution", "code_execution"
    ),
    "url_context_call": ServerToolSpec(
        "url_context_result", "web_search", "url_context"
    ),
    "google_maps_call": ServerToolSpec(
        "google_maps_result", "web_search", "google_maps"
    ),
    "file_search_call": ServerToolSpec(
        "file_search_result", "web_search", "file_search"
    ),
    "mcp_server_tool_call": ServerToolSpec(
        "mcp_server_tool_result", "mcp_call", "mcp_server_tool"
    ),
    "retrieval_call": ServerToolSpec("retrieval_result", "web_search", "retrieval"),
    "tool_search_call": ServerToolSpec(
        "tool_search_result", "web_search", "tool_search"
    ),
    "processing_call": ServerToolSpec(
        "processing_result", "code_execution", "processing"
    ),
}

SERVER_TOOL_RESULT_SPECS: dict[str, ServerToolSpec] = {
    spec.result_type: spec for spec in SERVER_TOOL_CALL_SPECS.values()
}


class ErrorCodeMessage(NamedTuple):
    """Normalized `(code, message)` extracted from an Interactions error object."""

    code: str | None
    message: str | None


class InteractionsModelInfo(Protocol):
    """Model capability surface required by Interactions API conversion."""

    def service_model_name(self) -> str: ...
    def model_family(self) -> str: ...
    def is_gemini(self) -> bool: ...
    def is_gemini_1_5(self) -> bool: ...
    def is_gemini_thinking(self) -> bool: ...
    def is_gemini_thinking_only(self) -> bool: ...
    def supports_minimal_thinking(self) -> bool: ...
    def supports_xhigh_thinking(self) -> bool: ...


class _GaosSentinels(NamedTuple):
    unset: Any
    unset_type: type[Any] | None
    unset_sentinel: str
    base_model: type[Any] | None


@functools.cache
def _gaos_sentinels() -> _GaosSentinels:
    """Resolve optional `google.genai._gaos.types.basemodel` sentinels lazily."""
    try:
        from google.genai._gaos.types.basemodel import (  # noqa: PLC2701  # google-genai does not publicly export its Interactions UNSET sentinel or BaseModel; needed to omit unset fields when normalizing SDK responses
            UNSET,
            UNSET_SENTINEL,
            BaseModel,
        )

        return _GaosSentinels(
            unset=UNSET,
            unset_type=type(UNSET),
            unset_sentinel=str(UNSET_SENTINEL),
            base_model=BaseModel,
        )
    except ImportError:
        return _GaosSentinels(
            unset=object(),
            unset_type=None,
            unset_sentinel=_FALLBACK_UNSET_SENTINEL,
            base_model=None,
        )


def is_int(value: Any) -> TypeGuard[int]:
    """Return True when `value` is a true integer (excluding `bool`)."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_unset(value: Any) -> bool:
    """Return True if value is the SDK's UNSET object or UNSET_SENTINEL string."""
    sentinels = _gaos_sentinels()
    if value is sentinels.unset:
        return True
    if sentinels.unset_type is not None and isinstance(value, sentinels.unset_type):
        return True
    return isinstance(value, str) and value == sentinels.unset_sentinel


def as_str(value: Any) -> str | None:
    """Return plain `str` for string-like values (or None)."""
    if value is None or is_unset(value):
        return None
    if isinstance(value, str):
        # Coerce non-Enum str subclasses (such as the SDK's UnrecognizedStr) to plain str.
        return value if isinstance(value, Enum) else str(value)
    return None


def optional_int(data: Mapping[str, Any] | None, field: str) -> int | None:
    """Read an optional non-bool integer from a normalized mapping."""
    if data is None:
        return None
    val = data.get(field)
    return int(val) if is_int(val) else None


def int_or_zero(data: Mapping[str, Any] | None, field: str) -> int:
    """Read an optional non-negative integer from a normalized mapping."""
    val = optional_int(data, field)
    return max(val, 0) if val is not None else 0


def serialize_interactions_obj(obj: Any) -> Any:
    """Normalize Interactions SDK models and nested containers to plain JSON types.

    Intended to be called once at the provider entry boundary; internal helpers
    operate directly on the returned plain dicts, lists, and primitives.
    """
    if is_unset(obj):
        return None
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, Enum):
        return serialize_interactions_obj(obj.value)
    # Coerce int/str subclasses (such as the SDK's UnrecognizedInt/UnrecognizedStr).
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, float):
        return obj
    if isinstance(obj, str):
        return str(obj)
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode("ascii")

    if isinstance(obj, PydanticBaseModel):
        sentinels = _gaos_sentinels()
        is_gaos = sentinels.base_model is not None and isinstance(
            obj, sentinels.base_model
        )
        dumped = obj.model_dump(
            mode="json",
            by_alias=True,
            exclude_unset=is_gaos,
        )
        return serialize_interactions_obj(dumped)

    if isinstance(obj, Mapping):
        return {
            str(k): serialize_interactions_obj(v)
            for k, v in obj.items()
            if not is_unset(v)
        }

    if isinstance(obj, (list, tuple)):
        return [serialize_interactions_obj(item) for item in obj if not is_unset(item)]

    return str(obj)


def normalize_service_tier(service_tier: Any) -> str | None:
    """Normalize optional `service_tier` without restricting future server tiers."""
    if service_tier is None:
        return None
    if not isinstance(service_tier, str) or not service_tier.strip():
        detail = (
            "empty string"
            if isinstance(service_tier, str)
            else type(service_tier).__name__
        )
        raise ValueError(f"service_tier must be a non-empty string, got {detail}.")
    return service_tier.strip().lower()


def option_enabled(options: Mapping[str, Any], key: str) -> bool:
    """Return True when a tool option key is enabled via `True` or a config mapping."""
    val = options.get(key)
    return val is True or isinstance(val, Mapping)


def interactions_model_call_filter(
    key: JsonValue | None, value: JsonValue
) -> JsonValue:
    """Redact inline base64 media payloads in Interactions `ModelCall` logs.

    Requires a slash-delimited `mime_type` and wire-only media keys so client
    function arguments or results with arbitrary `{"type": "document", "data": ...}`
    stay intact.
    """
    del key
    if isinstance(value, dict):
        media_type = value.get("type")
        media_data = value.get("data")
        mime_type = value.get("mime_type")
        if (
            isinstance(media_type, str)
            and media_type in MEDIA_TYPES
            and isinstance(media_data, str)
            and len(media_data) > 0
            and isinstance(mime_type, str)
            and "/" in mime_type
            and set(value.keys()) <= _MEDIA_WIRE_KEYS
        ):
            return {**value, "data": BASE_64_DATA_REMOVED}
    return value


def extract_error_code_and_message(
    body: Any, fallback_message: str | None = None
) -> ErrorCodeMessage:
    """Extract normalized `(code, message)` from an Interactions error mapping."""
    code: str | None = None
    message: str | None = None
    if isinstance(body, Mapping):
        sources: tuple[Mapping[str, Any], ...] = (
            (body["error"], body) if isinstance(body.get("error"), Mapping) else (body,)
        )
        for src in sources:
            if code is None:
                raw_code = src.get("code")
                if raw_code is None or str(raw_code) == "":
                    raw_code = src.get("status")
                if raw_code is not None and str(raw_code):
                    code = str(raw_code)
            if message is None:
                raw_msg = src.get("message")
                if isinstance(raw_msg, str) and raw_msg:
                    message = raw_msg
    return ErrorCodeMessage(code=code, message=message or fallback_message)


def _has_positive_usage_count(usage: Mapping[str, Any]) -> bool:
    return any(
        isinstance(v, int) and not isinstance(v, bool) and v > 0
        for k, v in usage.items()
        if k.endswith("_tokens")
    )


def extract_error_usage(body: Any) -> dict[str, Any] | None:
    """Extract optional billed `usage` attached to a refusal/error payload."""
    if not isinstance(body, Mapping):
        return None
    err = body.get("error")
    candidates: tuple[Any, ...] = (
        (err.get("usage"), body.get("usage"))
        if isinstance(err, Mapping)
        else (body.get("usage"),)
    )
    fallback: dict[str, Any] | None = None
    for raw_usage in candidates:
        if raw_usage is None or is_unset(raw_usage):
            continue
        serialized = serialize_interactions_obj(raw_usage)
        if not isinstance(serialized, dict) or not serialized:
            continue
        if _has_positive_usage_count(serialized):
            return serialized
        if fallback is None:
            fallback = serialized
    return fallback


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


def is_convertible_interactions_error(code: str | None, message: str | None) -> bool:
    """Return True if an Interactions error converts to a non-raising `ModelOutput`."""
    return (
        is_interactions_blocked_error(code, message)
        or is_interactions_context_overflow(code, message)
        or is_interactions_max_tokens_error(code)
    )


def is_google_model_name(model: str | None) -> bool:
    """Return True if `model` identifies a Google/Gemini model or is unset."""
    if not model:
        return True
    norm = model.strip().lower()
    if norm.startswith(
        (
            "google/",
            "vertex/",
            "models/",
            "publishers/google/",
            "gemini",
            "deep-research",
        )
    ):
        return True
    if "/publishers/google/" in norm:
        return True
    if norm.startswith("projects/") and ("gemini" in norm or "gemma" in norm):
        return True
    if "/" in norm:
        return False
    return "gemini" in norm or "gemma" in norm
