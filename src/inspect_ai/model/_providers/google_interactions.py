"""Provider execution layer for Google Gemini Interactions API.

Mirrors `openai_responses.py` for Google's Interactions API across both the
Gemini Developer API (`google/<model>`) and Vertex AI (`google/vertex/<model>`):
- Stateless (`store=False`) and stateful (`interactions_store=True` /
  `previous_interaction_id`) execution
- SSE streaming with per-step accumulation (`StepStart`/`StepDelta`/`StepStop`)
  and multi-hop continuation merging
- Background execution polling (`interactions.get`) with shielded cancellation
  (`interactions.cancel`)
- AnyIO/Trio-compatible hook adaptation for `google-genai`'s async Interactions
  resource
- Structured error handling and retry classification for
  `google.genai._interactions_errors`, `ContinuationInterruptedError`, SSE
  `ErrorEvent`, and HTTP-200 `status="failed"` responses
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from logging import getLogger
from typing import Any, Callable, cast

import anyio
import google.genai._interactions_errors as interactions_errors
import httpx
from google.genai import Client
from google.genai._gaos._hooks.adapters import (
    SyncToAsyncAfterErrorAdapter,
    SyncToAsyncAfterParseErrorAdapter,
    SyncToAsyncAfterSuccessAdapter,
    SyncToAsyncBeforeRequestAdapter,
)
from google.genai._gaos._hooks.asynctypes import (
    AsyncAfterErrorHook,
    AsyncAfterParseErrorHook,
    AsyncAfterSuccessHook,
    AsyncBeforeRequestHook,
)
from google.genai._gaos._hooks.types import (
    AfterErrorContext,
    AfterErrorHook,
    AfterParseErrorContext,
    AfterParseErrorHook,
    AfterSuccessContext,
    AfterSuccessHook,
    BeforeRequestContext,
    BeforeRequestHook,
)
from google.genai.errors import ContinuationInterruptedError
from google.genai.types import (
    SafetySetting,
    SafetySettingDict,
)
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from inspect_ai._util.http import (
    is_retryable_http_status,
    parse_retry_after,
    parse_retry_after_from_exception,
)
from inspect_ai._util.httpx import log_httpx_retry_attempt
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.model._chat_message import ChatMessage, ChatMessageAssistant
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._model_call import ModelCall, as_error_response
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    StopCategory,
    StopDetails,
)
from inspect_ai.model._stream import (
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_start,
)
from inspect_ai.tool import ToolChoice, ToolInfo

from ._google_interactions import (
    InteractionsModelInfo,
    interactions_generation_config,
    interactions_input_steps,
    interactions_model_call_filter,
    interactions_model_output,
    interactions_safety_settings,
    interactions_tools,
    interactions_warn_scope,
    redact_interactions_mcp_tools,
    resolve_stateful_chain,
    resolve_store_mode,
    serialize_interactions_obj,
    warn_interactions_once,
)
from .util.hooks import HttpHooks, polling

logger = getLogger(__name__)

VALID_INTERACTIONS_SERVICE_TIERS: frozenset[str] = frozenset(
    {"standard", "flex", "priority", "deferred"}
)
VALID_VERTEX_INTERACTIONS_LOCATIONS: frozenset[str] = frozenset({"global", "us", "eu"})

# Keys managed directly by Inspect or explicitly disallowed on Interactions API.
_MANAGED_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "input",
        "system_instruction",
        "tools",
        "generation_config",
        "response_format",
        "safety_settings",
        "store",
        "background",
        "previous_interaction_id",
        "service_tier",
        "stream",
        "cached_content",
    }
)

_INTERACTIONS_AUTO_ROUTE_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "previous_interaction_id",
        "agent",
        "agent_config",
        "background",
        "store",
        "service_tier",
    }
)

_SAFETY_MARKERS: tuple[str, ...] = (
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

_CONTEXT_OVERFLOW_MARKERS: tuple[str, ...] = (
    "maximum number of tokens",
    "size exceeds the limit",
    "exceeds the maximum",
    "context_length",
    "max_context",
    "token_limit",
    "too_long",
    "exceeds_context",
    "input_too_large",
    "prompt_too_long",
    "context_window",
)

_NON_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "invalid_argument",
        "failed_precondition",
        "out_of_range",
        "unauthenticated",
        "permission_denied",
        "not_found",
        "already_exists",
        "unimplemented",
        "safety",
        "content_filter",
        "content_blocked",
        "policy_violation",
        "bad_request",
        "cancelled",
        "canceled",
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
        "resource_exhausted",
        "rate_limit",
        "rate_limit_exceeded",
        "too_many_requests",
        "429",
    }
)

_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "internal",
        "internal_error",
        "server_error",
        "unavailable",
        "service_unavailable",
        "deadline_exceeded",
        "timeout",
        "request_timeout",
        "overloaded",
        "transient",
        "stream_incomplete",
        "unknown",
        "aborted",
        "408",
        "500",
        "502",
        "503",
        "504",
    }
)

_POLL_SCHEDULE_SECONDS: tuple[float, ...] = (0.05, 0.2, 0.5, 1.0, 2.0, 5.0)

try:
    import httpx2 as _httpx2

    _HTTPX_RETRYABLE_ERRORS: tuple[type[BaseException], ...] = (
        httpx.TimeoutException,
        httpx.ConnectError,
        httpx.RemoteProtocolError,
        httpx.ReadError,
        httpx.WriteError,
        httpx.CloseError,
        _httpx2.TimeoutException,
        _httpx2.ConnectError,
        _httpx2.RemoteProtocolError,
        _httpx2.ReadError,
        _httpx2.WriteError,
        _httpx2.CloseError,
    )
except ImportError:
    _HTTPX_RETRYABLE_ERRORS = (
        httpx.TimeoutException,
        httpx.ConnectError,
        httpx.RemoteProtocolError,
        httpx.ReadError,
        httpx.WriteError,
        httpx.CloseError,
    )


class GoogleInteractionsError(Exception):
    """Structured error surfaced by an Interactions API response or SSE stream."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool = False,
        rate_limit: bool = False,
        status_code: int | None = None,
        interaction_id: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.rate_limit = rate_limit
        self.status_code = status_code
        self.interaction_id = interaction_id
        self.body = body


# ---------------------------------------------------------------------------
# AnyIO / Trio Hook Compatibility Adapter
# ---------------------------------------------------------------------------


class _AnyIOBeforeRequestAdapter(AsyncBeforeRequestHook):
    def __init__(self, sync_hook: BeforeRequestHook) -> None:
        self._sync_hook = sync_hook

    async def before_request(
        self, hook_ctx: BeforeRequestContext, request: httpx.Request
    ) -> httpx.Request | Exception:
        return await anyio.to_thread.run_sync(
            self._sync_hook.before_request, hook_ctx, request
        )


class _AnyIOAfterSuccessAdapter(AsyncAfterSuccessHook):
    def __init__(self, sync_hook: AfterSuccessHook) -> None:
        self._sync_hook = sync_hook

    async def after_success(
        self, hook_ctx: AfterSuccessContext, response: httpx.Response
    ) -> httpx.Response | Exception:
        return await anyio.to_thread.run_sync(
            self._sync_hook.after_success, hook_ctx, response
        )


class _AnyIOAfterErrorAdapter(AsyncAfterErrorHook):
    def __init__(self, sync_hook: AfterErrorHook) -> None:
        self._sync_hook = sync_hook

    async def after_error(
        self,
        hook_ctx: AfterErrorContext,
        response: httpx.Response | None,
        error: Exception | None,
    ) -> tuple[httpx.Response | None, Exception | None] | Exception:
        return await anyio.to_thread.run_sync(
            self._sync_hook.after_error, hook_ctx, response, error
        )


class _AnyIOAfterParseErrorAdapter(AsyncAfterParseErrorHook):
    def __init__(self, sync_hook: AfterParseErrorHook) -> None:
        self._sync_hook = sync_hook

    async def after_parse_error(
        self,
        hook_ctx: AfterParseErrorContext,
        response: httpx.Response,
        error: Exception,
    ) -> Exception:
        return await anyio.to_thread.run_sync(
            self._sync_hook.after_parse_error, hook_ctx, response, error
        )


def _ensure_anyio_interactions_hooks(interactions_resource: Any) -> None:
    """Replace asyncio-only hook adapters on an Interactions resource with anyio.

    `google-genai`'s generated `AsyncSDKHooks` wraps synchronous auth/error
    hooks with `asyncio.to_thread`, which raises `RuntimeError: no running
    event loop` under `trio`. Replacing those per-instance adapters with
    `anyio.to_thread.run_sync` keeps both `asyncio` and `trio` working cleanly
    with zero global mutation.
    """
    sdk_config = getattr(interactions_resource, "sdk_configuration", None)
    if sdk_config is None:
        return
    async_hooks = getattr(sdk_config, "__dict__", {}).get("_async_hooks")
    if async_hooks is None:
        return

    before = getattr(async_hooks, "before_request_hooks", None)
    if isinstance(before, list):
        async_hooks.before_request_hooks = [
            _AnyIOBeforeRequestAdapter(h._sync_hook)
            if isinstance(h, SyncToAsyncBeforeRequestAdapter)
            else h
            for h in before
        ]

    after_success = getattr(async_hooks, "after_success_hooks", None)
    if isinstance(after_success, list):
        async_hooks.after_success_hooks = [
            _AnyIOAfterSuccessAdapter(h._sync_hook)
            if isinstance(h, SyncToAsyncAfterSuccessAdapter)
            else h
            for h in after_success
        ]

    after_error = getattr(async_hooks, "after_error_hooks", None)
    if isinstance(after_error, list):
        async_hooks.after_error_hooks = [
            _AnyIOAfterErrorAdapter(h._sync_hook)
            if isinstance(h, SyncToAsyncAfterErrorAdapter)
            else h
            for h in after_error
        ]

    after_parse = getattr(async_hooks, "after_parse_error_hooks", None)
    if isinstance(after_parse, list):
        async_hooks.after_parse_error_hooks = [
            _AnyIOAfterParseErrorAdapter(h._sync_hook)
            if isinstance(h, SyncToAsyncAfterParseErrorAdapter)
            else h
            for h in after_parse
        ]


# ---------------------------------------------------------------------------
# Validation & Error Classification Helpers
# ---------------------------------------------------------------------------


def validate_service_tier(service_tier: str | None) -> str | None:
    """Validate optional Interactions `service_tier` value."""
    if service_tier is None:
        return None
    if not isinstance(service_tier, str) or not service_tier.strip():
        raise ValueError(f"Invalid Interactions service_tier: {service_tier!r}")
    normalized = service_tier.strip().lower()
    if normalized not in VALID_INTERACTIONS_SERVICE_TIERS:
        valid = ", ".join(sorted(VALID_INTERACTIONS_SERVICE_TIERS))
        raise ValueError(
            f"Invalid Interactions service_tier {service_tier!r}; "
            f"expected one of: {valid}."
        )
    return normalized


def validate_vertex_interactions_location(location: str | None) -> None:
    """Validate that a Vertex AI location supports the Interactions API."""
    if location is None or not str(location).strip():
        return
    normalized = str(location).strip().lower()
    if normalized not in VALID_VERTEX_INTERACTIONS_LOCATIONS:
        raise ValueError(
            f"Vertex AI Interactions API does not support location {location!r}. "
            "Supported locations are 'global', 'us', and 'eu'."
        )


def has_interactions_only_extra_body(config: GenerateConfig) -> bool:
    """Return True if `config.extra_body` requests an Interactions-only field."""
    if not isinstance(config.extra_body, Mapping):
        return False
    return any(
        k in config.extra_body and config.extra_body[k] is not None
        for k in _INTERACTIONS_AUTO_ROUTE_EXTRA_BODY_KEYS
    )


def has_interactions_only_tool(tools: Sequence[ToolInfo]) -> bool:
    """Return True if any tool requires Interactions API (not supported by GenerateContent)."""
    from inspect_ai.tool._mcp._remote import is_mcp_server_tool

    for tool in tools:
        if is_mcp_server_tool(tool):
            return True
        options = tool.options if isinstance(tool.options, Mapping) else {}
        opt_type = options.get("type")
        if opt_type in ("mcp_server", "file_search", "url_context", "google_maps"):
            return True
        if any(
            key in options
            for key in ("mcp_server", "file_search", "url_context", "google_maps")
        ):
            return True
    return False


def _extract_error_code_and_message(
    body: Any, fallback_message: str | None = None
) -> tuple[str | None, str]:
    """Extract normalized `(code, message)` from an Interactions error body."""
    code: str | None = None
    message: str | None = None

    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping):
            raw_code = err.get("code") or err.get("status")
            if raw_code is not None and str(raw_code):
                code = str(raw_code)
            raw_msg = err.get("message")
            if isinstance(raw_msg, str) and raw_msg:
                message = raw_msg
        if code is None:
            raw_code = body.get("code") or body.get("status")
            if raw_code is not None and str(raw_code):
                code = str(raw_code)
        if message is None:
            raw_msg = body.get("message")
            if isinstance(raw_msg, str) and raw_msg:
                message = raw_msg

    return code, message or fallback_message or "Interactions API error"


def _is_safety_text(code: str | None, message: str | None) -> bool:
    norm_code = (code or "").strip().lower()
    if any(marker in norm_code for marker in _SAFETY_MARKERS):
        return True
    norm_msg = (
        (message or "")
        .lower()
        .replace("safety_settings", "")
        .replace("safety_setting", "")
    )
    return any(marker in norm_msg for marker in _SAFETY_MARKERS)


def _is_context_overflow_text(code: str | None, message: str | None) -> bool:
    combined = f"{code or ''} {message or ''}".lower()
    return any(marker in combined for marker in _CONTEXT_OVERFLOW_MARKERS)


def _classify_interactions_error_code(
    code: str | None, message: str | None
) -> tuple[bool, bool]:
    """Return `(retryable, rate_limit)` for an Interactions status/SSE error entry."""
    norm_code = (code or "").strip().lower()
    combined = f"{norm_code} {(message or '').lower()}"

    if _is_safety_text(code, message) or _is_context_overflow_text(code, message):
        return False, False
    if norm_code in _NON_RETRYABLE_ERROR_CODES:
        return False, False
    if (
        norm_code in _RATE_LIMIT_ERROR_CODES
        or "resource_exhausted" in combined
        or "rate limit" in combined
    ):
        return True, True
    if norm_code in _RETRYABLE_ERROR_CODES:
        return True, False
    if any(
        tok in combined
        for tok in (
            "internal",
            "unavailable",
            "timeout",
            "timed out",
            "deadline",
            "overloaded",
            "transient",
            "500",
            "502",
            "503",
            "504",
        )
    ):
        return True, False
    return False, False


def _retry_after_from_interactions_error(
    ex: interactions_errors.APIStatusError,
) -> float | None:
    parsed = parse_retry_after_from_exception(ex)
    if parsed is not None:
        return parsed
    response = getattr(ex, "response", None)
    headers = getattr(response, "headers", None)
    if isinstance(headers, Mapping):
        return parse_retry_after(headers)
    return None


def is_interactions_auth_failure(ex: BaseException) -> bool:
    """Return True if `ex` is an Interactions API authentication failure (HTTP 401)."""
    if isinstance(ex, interactions_errors.AuthenticationError):
        return True
    if isinstance(ex, interactions_errors.APIStatusError):
        return ex.status_code == 401
    if isinstance(ex, GoogleInteractionsError):
        return ex.status_code == 401
    return False


def should_retry_interactions_error(ex: BaseException) -> RetryDecision | None:
    """Classify retryability for Interactions API, continuation, and httpx errors.

    Returns `None` for unrelated exceptions so `GoogleGenAIAPI.should_retry()`
    can fall through to its GenerateContent classification logic.
    """
    if isinstance(ex, GoogleInteractionsError):
        if not ex.retryable:
            return RetryDecision.no()
        if ex.rate_limit:
            return RetryDecision.rate_limit()
        return RetryDecision.transient()

    if isinstance(ex, ContinuationInterruptedError):
        cause = ex.__cause__
        if cause is None or isinstance(cause, TimeoutError):
            return RetryDecision.transient()
        nested = should_retry_interactions_error(cause)
        if nested is not None:
            return nested
        return RetryDecision.transient()

    if isinstance(ex, interactions_errors.APIStatusError):
        status = ex.status_code
        if status is None or not is_retryable_http_status(status):
            return RetryDecision.no()
        retry_after = _retry_after_from_interactions_error(ex)
        if status == 429:
            return RetryDecision.rate_limit(retry_after=retry_after)
        combined = f"{ex.message or ''} {ex.body or ''}".upper()
        if status == 503 and "RESOURCE_EXHAUSTED" in combined:
            return RetryDecision.rate_limit(retry_after=retry_after)
        return RetryDecision.transient(retry_after=retry_after)

    if isinstance(
        ex,
        (interactions_errors.APITimeoutError, interactions_errors.APIConnectionError),
    ):
        return RetryDecision.transient()

    if isinstance(ex, interactions_errors.GeminiNextGenAPIClientError):
        return RetryDecision.no()

    if isinstance(ex, _HTTPX_RETRYABLE_ERRORS):
        return RetryDecision.transient()

    return None


def _handle_interactions_bad_request(
    ex: interactions_errors.BadRequestError, model_name: str
) -> ModelOutput | Exception:
    """Map HTTP 400 Interactions errors to `ModelOutput` where appropriate."""
    code, message = _extract_error_code_and_message(ex.body, ex.message)
    if _is_context_overflow_text(code, message):
        return ModelOutput.from_content(
            model_name,
            content=message,
            stop_reason="model_length",
        )
    if _is_safety_text(code, message):
        stop_details = StopDetails(
            type=code or "safety",
            explanation=message,
            categories=[StopCategory(category=code or "safety")],
        )
        return ModelOutput(
            model=model_name,
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(
                        content="", model=model_name, source="generate"
                    ),
                    stop_reason="content_filter",
                    stop_details=stop_details,
                )
            ],
            error=message,
        )
    return ex


def _check_failed_interaction(
    interaction: Any,
    model_name: str,
    *,
    first_hop_input_tokens: int | None = None,
    request_previous_interaction_id: str | None = None,
    computer_use: bool = False,
) -> ModelOutput | None:
    """Inspect a completed/terminal interaction with `status == 'failed'`.

    Returns a `ModelOutput` for safety or context-length blocks, raises
    `GoogleInteractionsError` for transient/non-safety failures (marking
    retryable errors so Inspect's retry loop recovers), or returns `None` when
    status is not `'failed'`.
    """
    serialized = serialize_interactions_obj(interaction)
    if not isinstance(serialized, dict):
        return None
    status = str(serialized.get("status") or "").strip().lower()
    if status != "failed":
        return None

    raw_errors = serialized.get("errors")
    entries: list[tuple[str | None, str | None]] = []
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if isinstance(err, Mapping):
                c = err.get("code")
                m = err.get("message")
                entries.append(
                    (
                        str(c) if c is not None and str(c) else None,
                        str(m) if isinstance(m, str) and m else None,
                    )
                )

    if any(
        _is_safety_text(c, m) or _is_context_overflow_text(c, m) for c, m in entries
    ):
        return interactions_model_output(
            serialized,
            model_name,
            first_hop_input_tokens=first_hop_input_tokens,
            request_previous_interaction_id=request_previous_interaction_id,
            computer_use=computer_use,
        )

    retryable = False
    rate_limit = False
    primary_code: str | None = None
    messages: list[str] = []
    for c, m in entries:
        if primary_code is None and c is not None:
            primary_code = c
        if m:
            messages.append(m)
        is_ret, is_rl = _classify_interactions_error_code(c, m)
        if is_ret:
            retryable = True
        if is_rl:
            rate_limit = True

    if not entries:
        retryable = True

    combined_message = (
        "; ".join(messages)
        if messages
        else f"Interaction failed with status='failed' (code={primary_code or 'unknown'})."
    )
    interaction_id = serialized.get("id")
    raise GoogleInteractionsError(
        combined_message,
        code=primary_code or "failed",
        retryable=retryable,
        rate_limit=rate_limit,
        interaction_id=interaction_id
        if isinstance(interaction_id, str) and interaction_id
        else None,
        body={"errors": raw_errors} if raw_errors else serialized,
    )


# ---------------------------------------------------------------------------
# Streaming SSE Step & Multi-Hop Usage Accumulator
# ---------------------------------------------------------------------------


_USAGE_INT_FIELDS: tuple[str, ...] = (
    "total_input_tokens",
    "total_cached_tokens",
    "total_output_tokens",
    "total_thought_tokens",
    "total_tool_use_tokens",
    "total_tokens",
)

_USAGE_LIST_MERGE_KEYS: dict[str, tuple[str, str]] = {
    "input_tokens_by_modality": ("modality", "tokens"),
    "cached_tokens_by_modality": ("modality", "tokens"),
    "output_tokens_by_modality": ("modality", "tokens"),
    "tool_use_tokens_by_modality": ("modality", "tokens"),
    "grounding_tool_count": ("type", "count"),
}


def _merge_usage_dicts(
    accumulated: dict[str, Any] | None,
    hop_usage: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge Interactions usage dicts across continuation hops."""
    if not hop_usage:
        return accumulated
    if accumulated is None:
        merged = dict(hop_usage)
        if merged.get("initial_input_tokens") is None and isinstance(
            merged.get("total_input_tokens"), int
        ):
            merged["initial_input_tokens"] = merged["total_input_tokens"]
        return merged

    merged = dict(accumulated)
    for field_name in _USAGE_INT_FIELDS:
        a_val = merged.get(field_name)
        b_val = hop_usage.get(field_name)
        if isinstance(a_val, int) or isinstance(b_val, int):
            merged[field_name] = (a_val if isinstance(a_val, int) else 0) + (
                b_val if isinstance(b_val, int) else 0
            )

    for list_field, (key_name, count_name) in _USAGE_LIST_MERGE_KEYS.items():
        a_list = merged.get(list_field)
        b_list = hop_usage.get(list_field)
        if not isinstance(a_list, list) and not isinstance(b_list, list):
            continue
        by_key: dict[str, int] = {}
        order: list[str] = []
        for entry in [*(a_list or []), *(b_list or [])]:
            if not isinstance(entry, Mapping):
                continue
            k = str(entry.get(key_name, ""))
            cnt = entry.get(count_name)
            if k not in by_key:
                order.append(k)
                by_key[k] = 0
            if isinstance(cnt, int):
                by_key[k] += cnt
        merged[list_field] = [{key_name: k, count_name: by_key[k]} for k in order]

    for extra_key, extra_val in hop_usage.items():
        if (
            extra_key not in _USAGE_INT_FIELDS
            and extra_key not in _USAGE_LIST_MERGE_KEYS
            and extra_key != "initial_input_tokens"
        ):
            if isinstance(extra_val, list) and isinstance(merged.get(extra_key), list):
                merged[extra_key] = [*merged[extra_key], *extra_val]
            elif extra_key not in merged:
                merged[extra_key] = extra_val

    return merged


def _usage_output_tokens(usage: Any) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    out = usage.get("total_output_tokens")
    thought = usage.get("total_thought_tokens")
    total = (out if isinstance(out, int) else 0) + (
        thought if isinstance(thought, int) else 0
    )
    return total if total > 0 else None


@dataclass
class _InteractionsStreamAccumulator:
    """Reconstructs complete Interactions steps, usage, and metadata from SSE."""

    all_steps: list[dict[str, Any]] = field(default_factory=list)
    hop_steps: dict[int, dict[str, Any]] = field(default_factory=dict)
    arg_buffers: dict[int, list[str]] = field(default_factory=dict)
    continuation_ids: list[str] = field(default_factory=list)
    accumulated_usage: dict[str, Any] | None = None
    first_hop_input_tokens: int | None = None
    latest_interaction_id: str | None = None
    latest_model: str | None = None
    terminal_interaction: dict[str, Any] | None = None
    hop_count: int = 0

    def _record_interaction_id(self, interaction_id: Any) -> None:
        if isinstance(interaction_id, str) and interaction_id:
            self.latest_interaction_id = interaction_id
            if not self.continuation_ids or self.continuation_ids[-1] != interaction_id:
                self.continuation_ids.append(interaction_id)

    def _finalize_step(self, index: int) -> None:
        step = self.hop_steps.get(index)
        if step is None:
            return
        chunks = self.arg_buffers.pop(index, None)
        if chunks:
            raw_args = "".join(chunks)
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    step["arguments"] = parsed
                else:
                    step["arguments"] = {"value": parsed}
            except json.JSONDecodeError:
                if not step.get("arguments"):
                    step["arguments"] = {"raw": raw_args}

    def _flush_hop_steps(self, fallback_steps: Any = None) -> None:
        for idx in sorted(self.hop_steps):
            self._finalize_step(idx)
            self.all_steps.append(self.hop_steps[idx])
        if not self.hop_steps and isinstance(fallback_steps, list):
            for step in fallback_steps:
                if isinstance(step, dict):
                    self.all_steps.append(step)
        self.hop_steps.clear()
        self.arg_buffers.clear()

    async def process_event(self, event: Any) -> None:
        raw = serialize_interactions_obj(event)
        if not isinstance(raw, dict):
            report_model_stream_progress()
            return

        event_type = str(raw.get("event_type") or "")

        if event_type == "interaction.created":
            inter = raw.get("interaction")
            if isinstance(inter, dict):
                self._record_interaction_id(inter.get("id"))
                if isinstance(inter.get("model"), str) and inter["model"]:
                    self.latest_model = inter["model"]
            report_model_stream_progress()
            return

        if event_type == "interaction.status_update":
            self._record_interaction_id(raw.get("interaction_id"))
            report_model_stream_progress(_usage_output_tokens(raw.get("usage")))
            return

        if event_type == "step.start":
            index = raw.get("index")
            step = raw.get("step")
            if isinstance(index, int) and isinstance(step, dict):
                step_copy = dict(step)
                step_type = step_copy.get("type")
                if step_type == "model_output" and not isinstance(
                    step_copy.get("content"), list
                ):
                    step_copy["content"] = []
                elif (
                    step_type == "thought"
                    and "summary" in step_copy
                    and step_copy["summary"] is None
                ):
                    step_copy.pop("summary", None)
                self.hop_steps[index] = step_copy
            report_model_stream_progress()
            return

        if event_type == "step.delta":
            index = raw.get("index")
            delta = raw.get("delta")
            if isinstance(index, int) and isinstance(delta, dict):
                await self._apply_delta(index, delta)
            else:
                report_model_stream_progress()
            return

        if event_type == "step.stop":
            index = raw.get("index")
            if isinstance(index, int):
                self._finalize_step(index)
            report_model_stream_progress(_usage_output_tokens(raw.get("usage")))
            return

        if event_type == "interaction.completed":
            inter = raw.get("interaction")
            inter_dict: dict[str, Any] = dict(inter) if isinstance(inter, dict) else {}
            self.hop_count += 1
            self._record_interaction_id(inter_dict.get("id"))
            if isinstance(inter_dict.get("model"), str) and inter_dict["model"]:
                self.latest_model = inter_dict["model"]

            self._flush_hop_steps(fallback_steps=inter_dict.get("steps"))

            hop_usage = inter_dict.get("usage")
            if isinstance(hop_usage, dict):
                if self.first_hop_input_tokens is None:
                    init_in = hop_usage.get("initial_input_tokens")
                    tot_in = hop_usage.get("total_input_tokens")
                    if isinstance(init_in, int):
                        self.first_hop_input_tokens = init_in
                    elif isinstance(tot_in, int):
                        self.first_hop_input_tokens = tot_in
                self.accumulated_usage = _merge_usage_dicts(
                    self.accumulated_usage, hop_usage
                )
            report_model_stream_progress(
                _usage_output_tokens(self.accumulated_usage or hop_usage)
            )

            status = str(inter_dict.get("status") or "").strip().lower()
            if status == "requires_continuation":
                return

            final_interaction = dict(inter_dict)
            if not final_interaction.get("id") and self.latest_interaction_id:
                final_interaction["id"] = self.latest_interaction_id
            if not final_interaction.get("model") and self.latest_model:
                final_interaction["model"] = self.latest_model
            final_interaction["steps"] = list(self.all_steps)
            if self.accumulated_usage is not None:
                final_interaction["usage"] = self.accumulated_usage
            if len(self.continuation_ids) > 1 or (
                self.hop_count > 1 and self.continuation_ids
            ):
                final_interaction["continuation_ids"] = list(self.continuation_ids)
            self.terminal_interaction = final_interaction
            return

        if event_type == "error":
            err_obj = raw.get("error")
            code, message = _extract_error_code_and_message(
                {"error": err_obj} if isinstance(err_obj, Mapping) else raw,
                "Interactions SSE stream error",
            )
            retryable, rate_limit = _classify_interactions_error_code(code, message)
            raise GoogleInteractionsError(
                message,
                code=code or "server_error",
                retryable=retryable,
                rate_limit=rate_limit,
                interaction_id=self.latest_interaction_id,
                body=err_obj if isinstance(err_obj, Mapping) else raw,
            )

        report_model_stream_progress()

    async def _apply_delta(self, index: int, delta: dict[str, Any]) -> None:
        step = self.hop_steps.get(index)
        delta_type = str(delta.get("type") or "")

        if step is None:
            if delta_type in (
                "text",
                "text_annotation",
                "text_annotation_delta",
                "image",
                "audio",
                "video",
                "document",
            ):
                step = {"type": "model_output", "content": []}
            elif delta_type in ("thought_summary", "thought_signature"):
                step = {"type": "thought"}
            elif delta_type in ("arguments", "arguments_delta"):
                step = {"type": "function_call", "id": "", "name": "", "arguments": {}}
            else:
                step = {"type": delta_type or "unknown"}
            self.hop_steps[index] = step

        if delta_type == "text":
            text_chunk = delta.get("text")
            if isinstance(text_chunk, str):
                content_list = step.setdefault("content", [])
                if (
                    isinstance(content_list, list)
                    and content_list
                    and isinstance(content_list[-1], dict)
                    and content_list[-1].get("type") == "text"
                ):
                    content_list[-1]["text"] = (
                        str(content_list[-1].get("text", "")) + text_chunk
                    )
                elif isinstance(content_list, list):
                    content_list.append({"type": "text", "text": text_chunk})
                if model_stream_requested():
                    await report_model_stream_delta(StreamTextEvent(text=text_chunk))
                else:
                    report_model_stream_progress()
                return

        elif delta_type in ("text_annotation", "text_annotation_delta"):
            annotations = delta.get("annotations")
            if isinstance(annotations, list) and annotations:
                content_list = step.setdefault("content", [])
                if (
                    isinstance(content_list, list)
                    and content_list
                    and isinstance(content_list[-1], dict)
                    and content_list[-1].get("type") == "text"
                ):
                    existing = content_list[-1].setdefault("annotations", [])
                    if isinstance(existing, list):
                        existing.extend(annotations)
                elif isinstance(content_list, list):
                    content_list.append(
                        {"type": "text", "text": "", "annotations": list(annotations)}
                    )
            report_model_stream_progress()
            return

        elif delta_type == "thought_summary":
            chunk_text = self._extract_summary_delta_text(delta.get("content"))
            if chunk_text:
                summary_list = step.setdefault("summary", [])
                if (
                    isinstance(summary_list, list)
                    and summary_list
                    and isinstance(summary_list[-1], dict)
                    and summary_list[-1].get("type") == "text"
                ):
                    summary_list[-1]["text"] = (
                        str(summary_list[-1].get("text", "")) + chunk_text
                    )
                elif isinstance(summary_list, list):
                    summary_list.append({"type": "text", "text": chunk_text})
                if model_stream_requested():
                    await report_model_stream_delta(
                        StreamReasoningEvent(reasoning=chunk_text)
                    )
                else:
                    report_model_stream_progress()
                return

        elif delta_type == "thought_signature":
            sig = delta.get("signature")
            if isinstance(sig, str) and sig:
                existing_sig = step.get("signature")
                step["signature"] = (
                    (existing_sig + sig) if isinstance(existing_sig, str) else sig
                )
            report_model_stream_progress()
            return

        elif delta_type in ("arguments", "arguments_delta"):
            raw_args = delta.get("arguments")
            call_id = step.get("id") if isinstance(step.get("id"), str) else None
            fn_name = step.get("name") if isinstance(step.get("name"), str) else None
            if isinstance(raw_args, str):
                self.arg_buffers.setdefault(index, []).append(raw_args)
                if model_stream_requested():
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=raw_args,
                        )
                    )
                else:
                    report_model_stream_progress()
                return
            elif isinstance(raw_args, dict):
                current_args = step.get("arguments")
                if isinstance(current_args, dict):
                    current_args.update(raw_args)
                else:
                    step["arguments"] = dict(raw_args)
                if model_stream_requested():
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=json.dumps(raw_args, ensure_ascii=False),
                        )
                    )
                else:
                    report_model_stream_progress()
                return

        elif delta_type in ("image", "audio", "video", "document"):
            content_list = step.setdefault("content", [])
            if isinstance(content_list, list):
                media_item = {k: v for k, v in delta.items() if v is not None}
                content_list.append(media_item)
            report_model_stream_progress()
            return

        else:
            # Server-tool call/result deltas & future delta types: merge fields cleanly
            for k, v in delta.items():
                if k == "type" or v is None:
                    continue
                if isinstance(v, list) and isinstance(step.get(k), list):
                    step[k] = [*step[k], *v]
                elif isinstance(v, dict) and isinstance(step.get(k), dict):
                    step[k] = {**step[k], **v}
                else:
                    step[k] = v

        report_model_stream_progress()

    @staticmethod
    def _extract_summary_delta_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, Mapping):
            text = content.get("text")
            return text if isinstance(text, str) else ""
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            return "".join(parts)
        return ""


async def _generate_interactions_stream(
    interactions_resource: Any,
    create_kwargs: dict[str, Any],
    extra_headers: dict[str, str],
) -> tuple[dict[str, Any], int | None]:
    """Execute a streaming Interactions API call and return `(interaction_dict, first_hop_input_tokens)`."""
    report_model_stream_start()
    accumulator = _InteractionsStreamAccumulator()

    stream = await interactions_resource.create(
        **create_kwargs,
        extra_headers=extra_headers,
        automatic_continuation=True,
    )

    if hasattr(stream, "__aenter__"):
        async with stream as active_stream:
            async for event in active_stream:
                await accumulator.process_event(event)
    else:
        async for event in stream:
            await accumulator.process_event(event)

    if accumulator.terminal_interaction is None:
        raise GoogleInteractionsError(
            "Streaming Interactions response ended without a terminal interaction.completed event.",
            code="stream_incomplete",
            retryable=True,
            interaction_id=accumulator.latest_interaction_id,
        )

    return accumulator.terminal_interaction, accumulator.first_hop_input_tokens


# ---------------------------------------------------------------------------
# Background Polling & Shielded Cancellation
# ---------------------------------------------------------------------------


async def _wait_for_background_interaction(
    interactions_resource: Any,
    interaction: Any,
    model_name: str,
) -> Any:
    """Poll `interactions.get(id)` until terminal status; cancel shielded on cancellation."""
    serialized = serialize_interactions_obj(interaction)
    status = (
        str(serialized.get("status") or "").strip().lower()
        if isinstance(serialized, dict)
        else ""
    )
    interaction_id = (
        serialized.get("id")
        if isinstance(serialized, dict) and isinstance(serialized.get("id"), str)
        else None
    )

    if status not in {"in_progress", "queued"} or not interaction_id:
        return interaction

    @retry(
        wait=wait_exponential_jitter(),
        stop=stop_after_attempt(5) | stop_after_delay(60),
        retry=retry_if_exception_type(
            (
                interactions_errors.APIConnectionError,
                interactions_errors.APITimeoutError,
                interactions_errors.InternalServerError,
                *_HTTPX_RETRYABLE_ERRORS,
            )
        ),
        reraise=True,
        before_sleep=log_httpx_retry_attempt(f"background polling: {model_name}"),
    )
    async def poll_once(target_id: str) -> Any:
        with polling():
            return await interactions_resource.get(target_id)

    poll_index = 0
    current = interaction
    try:
        while status in {"in_progress", "queued"}:
            delay = _POLL_SCHEDULE_SECONDS[
                min(poll_index, len(_POLL_SCHEDULE_SECONDS) - 1)
            ]
            poll_index += 1
            await anyio.sleep(delay)
            current = await poll_once(interaction_id)
            cur_ser = serialize_interactions_obj(current)
            status = (
                str(cur_ser.get("status") or "").strip().lower()
                if isinstance(cur_ser, dict)
                else ""
            )
        return current
    except anyio.get_cancelled_exc_class():
        with anyio.move_on_after(5, shield=True):
            try:
                await interactions_resource.cancel(interaction_id)
            except BaseException as cancel_ex:
                logger.warning(
                    f"Error while attempting to cancel background interaction {interaction_id}: {cancel_ex}"
                )
        raise


# ---------------------------------------------------------------------------
# Main Provider Entry Point
# ---------------------------------------------------------------------------


async def generate_interactions(
    client: Client,
    http_hooks: HttpHooks,
    model_name: str,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
    *,
    model_info: InteractionsModelInfo,
    safety_settings: Sequence[SafetySettingDict | SafetySetting | Mapping[str, Any]],
    interactions_store: bool | None,
    background: bool | None,
    service_tier: str | None,
    streaming: bool,
    extra_body_filter: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    warned_scope: set[str] | None = None,
) -> tuple[ModelOutput | Exception, ModelCall]:
    """Generate a `ModelOutput` using Google's Gemini Interactions API."""
    with interactions_warn_scope(warned_scope):
        return await _generate_interactions_scoped(
            client=client,
            http_hooks=http_hooks,
            model_name=model_name,
            input=input,
            tools=tools,
            tool_choice=tool_choice,
            config=config,
            model_info=model_info,
            safety_settings=safety_settings,
            interactions_store=interactions_store,
            background=background,
            service_tier=service_tier,
            streaming=streaming,
            extra_body_filter=extra_body_filter,
        )


async def _generate_interactions_scoped(
    client: Client,
    http_hooks: HttpHooks,
    model_name: str,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
    *,
    model_info: InteractionsModelInfo,
    safety_settings: Sequence[SafetySettingDict | SafetySetting | Mapping[str, Any]],
    interactions_store: bool | None,
    background: bool | None,
    service_tier: str | None,
    streaming: bool,
    extra_body_filter: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[ModelOutput | Exception, ModelCall]:
    extra_body = (
        dict(config.extra_body) if isinstance(config.extra_body, Mapping) else {}
    )

    # Resolve per-call overrides from extra_body without mutating model defaults
    effective_store_arg = interactions_store
    if effective_store_arg is None and "store" in extra_body:
        raw_store = extra_body["store"]
        if isinstance(raw_store, bool):
            effective_store_arg = raw_store

    effective_background_arg = background
    if effective_background_arg is None and "background" in extra_body:
        raw_bg = extra_body["background"]
        if isinstance(raw_bg, bool):
            effective_background_arg = raw_bg

    if effective_background_arg is True and effective_store_arg is False:
        raise ValueError(
            "Interactions API background=True requires store=True "
            "(cannot combine background=True with interactions_store=False)."
        )

    effective_service_tier = service_tier
    if effective_service_tier is None and "service_tier" in extra_body:
        raw_tier = extra_body["service_tier"]
        effective_service_tier = validate_service_tier(
            raw_tier if isinstance(raw_tier, str) else str(raw_tier)
        )
    else:
        effective_service_tier = validate_service_tier(effective_service_tier)

    explicit_prev_id: str | None = None
    if "previous_interaction_id" in extra_body:
        raw_prev = extra_body["previous_interaction_id"]
        if isinstance(raw_prev, str) and raw_prev:
            explicit_prev_id = raw_prev

    if effective_store_arg is False and explicit_prev_id is not None:
        raise ValueError(
            "Interactions API cannot combine store=False with previous_interaction_id."
        )

    # Warn if Vertex AI Interactions explicitly uses v1 where long-decode
    # continuation_token (>65,536 tokens) requires v1beta1.
    effective_api_version = getattr(
        getattr(client, "_api_client", None), "_http_options", None
    )
    resolved_api_version = getattr(effective_api_version, "api_version", None)
    if (
        model_info.is_vertex()
        and isinstance(resolved_api_version, str)
        and resolved_api_version.strip().lower() == "v1"
        and (config.max_tokens is None or config.max_tokens > 65536)
    ):
        warn_interactions_once(
            "Vertex AI Interactions API with api_version='v1' does not support "
            "long-decode continuation_token (>65,536 tokens); use default "
            "'v1beta1' for multi-hop continuation."
        )

    # Resolve stateful chaining when store=True or explicit previous_interaction_id
    candidate_prev_id: str | None = None
    if explicit_prev_id is not None:
        chain_slice = resolve_stateful_chain(
            input, explicit_previous_interaction_id=explicit_prev_id
        )
        candidate_prev_id = chain_slice.previous_interaction_id or explicit_prev_id
    elif effective_store_arg is True:
        chain_slice = resolve_stateful_chain(input)
        candidate_prev_id = chain_slice.previous_interaction_id

    # Convert input steps & system instruction
    input_steps = interactions_input_steps(
        input,
        model_info,
        previous_interaction_id=candidate_prev_id,
    )

    # Resolve effective store/background mode (with Vertex mixed-turn guard)
    resolved_store = resolve_store_mode(
        interactions_store=effective_store_arg,
        background=effective_background_arg,
        previous_interaction_id=candidate_prev_id,
        steps=input_steps.steps,
        is_vertex=model_info.is_vertex(),
    )

    # Convert tools, generation_config, response_format, and safety_settings
    wire_tools = interactions_tools(tools, model_info, config) if tools else []
    has_computer_use = any(t.get("type") == "computer_use" for t in wire_tools)
    cfg_params = interactions_generation_config(
        config,
        tools,
        tool_choice,
        model_info,
        wire_tools=wire_tools,
    )
    wire_safety = interactions_safety_settings(
        safety_settings, is_vertex=model_info.is_vertex()
    )

    # Streaming and background execution are mutually exclusive
    use_stream = streaming and not resolved_store.background

    # Assemble canonical Interactions request body
    request_body: dict[str, Any] = {
        "model": model_name,
        "input": input_steps.steps,
        "store": resolved_store.store,
    }
    if input_steps.system_instruction:
        request_body["system_instruction"] = input_steps.system_instruction
    if wire_tools:
        request_body["tools"] = wire_tools
    if cfg_params.generation_config:
        request_body["generation_config"] = cfg_params.generation_config
    if cfg_params.response_format is not None:
        request_body["response_format"] = cfg_params.response_format
    if wire_safety:
        request_body["safety_settings"] = wire_safety
    if resolved_store.previous_interaction_id is not None:
        request_body["previous_interaction_id"] = resolved_store.previous_interaction_id
    if resolved_store.background:
        request_body["background"] = True
    if effective_service_tier is not None:
        request_body["service_tier"] = effective_service_tier
    if use_stream:
        request_body["stream"] = True

    # Forward unrecognized extra_body keys cleanly without overriding managed keys
    passthrough_extra = {
        k: v for k, v in extra_body.items() if k not in _MANAGED_EXTRA_BODY_KEYS
    }
    if extra_body_filter is not None and passthrough_extra:
        passthrough_extra = extra_body_filter(passthrough_extra)
    if passthrough_extra:
        request_body["extra_body"] = passthrough_extra

    # Ensure Trio/AnyIO hook compatibility on this per-call Interactions resource
    interactions_resource = client.aio.interactions
    _ensure_anyio_interactions_hooks(interactions_resource)

    with http_hooks.request() as request_id:
        extra_headers = {HttpHooks.REQUEST_ID_HEADER: request_id} | (
            config.extra_headers or {}
        )

        logged_request = redact_interactions_mcp_tools(
            {k: v for k, v in request_body.items() if k != "extra_body"}
            | passthrough_extra
        )
        model_call = set_active_model_event_call(
            request=logged_request,
            filter=interactions_model_call_filter,
        )

        create_kwargs = dict(request_body)
        if passthrough_extra:
            create_kwargs["extra_body"] = passthrough_extra
        else:
            create_kwargs.pop("extra_body", None)

        first_hop_input_tokens: int | None = None
        try:
            if use_stream:
                raw_response: Any
                (
                    raw_response,
                    first_hop_input_tokens,
                ) = await _generate_interactions_stream(
                    interactions_resource,
                    create_kwargs,
                    extra_headers=extra_headers,
                )
            elif resolved_store.background:
                raw_response = await interactions_resource.create(
                    **create_kwargs,
                    extra_headers=extra_headers,
                )
                raw_response = await _wait_for_background_interaction(
                    interactions_resource, raw_response, model_name
                )
            else:
                raw_response = await interactions_resource.create(
                    **create_kwargs,
                    extra_headers=extra_headers,
                    automatic_continuation=True,
                )
        except interactions_errors.BadRequestError as ex:
            model_call.set_error(
                as_error_response(
                    ex.body
                    if ex.body is not None
                    else {"error": {"message": str(ex.message), "code": ex.status_code}}
                ),
                http_hooks.end_request(request_id),
            )
            return _handle_interactions_bad_request(ex, model_name), model_call
        except interactions_errors.RateLimitError as ex:
            model_call.set_error(
                as_error_response(
                    ex.body
                    if ex.body is not None
                    else {"error": {"message": str(ex.message), "code": ex.status_code}}
                ),
                http_hooks.end_request(request_id),
            )
            msg = str(ex.message or "")
            if "quota" in msg and "limit: 0" in msg:
                return RuntimeError(msg), model_call
            raise
        except (
            interactions_errors.APIError,
            ContinuationInterruptedError,
            GoogleInteractionsError,
        ) as ex:
            err_payload: Any
            if (
                isinstance(ex, interactions_errors.APIStatusError)
                and ex.body is not None
            ):
                err_payload = ex.body
            elif isinstance(ex, GoogleInteractionsError) and ex.body is not None:
                err_payload = ex.body
            else:
                err_payload = {"error": {"message": str(ex)}}
            model_call.set_error(
                as_error_response(err_payload),
                http_hooks.end_request(request_id),
            )
            raise

        serialized_response = serialize_interactions_obj(raw_response)

        # Inspect HTTP-200 status="failed" before recording success response
        try:
            failed_output = _check_failed_interaction(
                serialized_response,
                model_name,
                first_hop_input_tokens=first_hop_input_tokens,
                request_previous_interaction_id=resolved_store.previous_interaction_id,
                computer_use=has_computer_use,
            )
        except GoogleInteractionsError as ex:
            model_call.set_error(
                as_error_response(
                    ex.body if ex.body is not None else {"error": {"message": str(ex)}}
                ),
                http_hooks.end_request(request_id),
            )
            raise

        model_call.set_response(
            cast(dict[str, Any], serialized_response)
            if isinstance(serialized_response, dict)
            else {"response": serialized_response},
            http_hooks.end_request(request_id),
        )

        if failed_output is not None:
            return failed_output, model_call

        output = interactions_model_output(
            serialized_response,
            model_name,
            first_hop_input_tokens=first_hop_input_tokens,
            request_previous_interaction_id=resolved_store.previous_interaction_id,
            computer_use=has_computer_use,
        )
        return output, model_call
