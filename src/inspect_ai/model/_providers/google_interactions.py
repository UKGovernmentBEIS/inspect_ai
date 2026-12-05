"""Provider execution layer for Google's Gemini Interactions API.

Mirrors `openai_responses.py` for Google's Interactions API across both the
Gemini Developer API (`google/<model>`) and Vertex AI (`google/vertex/<model>`):
- Stateless (`store=False`) and verified stateful (`interactions_store=True` /
  `previous_interaction_id`) execution
- SSE streaming with per-step accumulation, checkpoint resume handling, and
  multi-hop continuation merging
- Background and agent execution polling (`interactions.get`) with shielded
  cancellation (`interactions.cancel`)
- On-demand Trio hook adaptation (loaded only under the `trio` async backend)
- Exact error-code handling and retry classification
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from logging import getLogger
from types import ModuleType
from typing import Any, cast

import anyio
import httpx
from google.genai import Client
from google.genai.types import SafetySetting, SafetySettingDict
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from inspect_ai._util._async import current_async_backend
from inspect_ai._util.http import (
    is_retryable_http_status,
    parse_retry_after,
    parse_retry_after_from_exception,
)
from inspect_ai._util.httpx import log_httpx_retry_attempt
from inspect_ai._util.logger import warn_once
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
    report_model_stream_restart,
    report_model_stream_start,
)
from inspect_ai.tool import ToolChoice, ToolInfo

from ._google_interactions import (
    RAW_TOOL_ARGUMENTS_KEY,
    InteractionsModelInfo,
    _is_int,
    interactions_generation_config,
    interactions_input_steps,
    interactions_model_call_filter,
    interactions_model_output,
    interactions_safety_settings,
    interactions_tools,
    interactions_usage_input_context_tokens,
    is_interactions_blocked_error,
    is_interactions_context_overflow,
    is_interactions_max_tokens_error,
    redact_interactions_mcp_tools,
    resolve_stateful_chain,
    resolve_store_mode,
    serialize_interactions_obj,
)
from .util.hooks import HttpHooks, polling

logger = getLogger(__name__)

# Top-level `interactions.create(...)` parameters accepted directly by google-genai
# that callers may supply via `config.extra_body` without conflicting with Inspect.
_DIRECT_CREATE_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "agent",
        "agent_config",
        "cached_content",
        "continuation_token",
        "environment",
        "labels",
        "response_mime_type",
        "response_modalities",
        "webhook_config",
    }
)

# `extra_body` keys explicitly consumed and handled by `generate_interactions`.
_CONSUMED_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "store",
        "background",
        "previous_interaction_id",
        "service_tier",
        "safety_settings",
        "generation_config",
        *_DIRECT_CREATE_EXTRA_BODY_KEYS,
    }
)

# `extra_body` keys owned by Inspect that are ignored with a one-time warning.
_INSPECT_OWNED_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "input",
        "system_instruction",
        "tools",
        "response_format",
        "stream",
    }
)

# `extra_body` keys that select Interactions API when `interactions_api` is unset.
_AUTO_ROUTE_VALUE_KEYS: frozenset[str] = frozenset(
    {
        "previous_interaction_id",
        "agent",
        "agent_config",
        "environment",
        "service_tier",
    }
)
_AUTO_ROUTE_BOOL_TRUE_KEYS: frozenset[str] = frozenset({"background", "store"})

# Canonical Google Interactions API error codes.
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
    }
)

_POLL_SCHEDULE_SECONDS: tuple[float, ...] = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0)

_NON_TERMINAL_STATUSES: frozenset[str] = frozenset({"in_progress", "queued"})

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


# ---------------------------------------------------------------------------
# Lazy SDK Error & Trio Hook Helpers
# ---------------------------------------------------------------------------


@functools.cache
def _sdk_interactions_errors() -> ModuleType | None:
    """Import `google.genai._interactions_errors` lazily and defensively."""
    try:
        import google.genai._interactions_errors as mod

        return mod
    except ImportError:
        return None


@functools.cache
def _sdk_continuation_error_type() -> type[BaseException] | None:
    """Import `ContinuationInterruptedError` lazily (added in newer google-genai)."""
    try:
        from google.genai.errors import ContinuationInterruptedError

        return ContinuationInterruptedError
    except ImportError:
        return None


def _is_sdk_error(ex: BaseException, *class_names: str) -> bool:
    """Check whether `ex` is an instance of named `_interactions_errors` classes."""
    mod = _sdk_interactions_errors()
    if mod is None:
        return False
    types = tuple(
        cls
        for name in class_names
        if isinstance((cls := getattr(mod, name, None)), type)
        and issubclass(cls, BaseException)
    )
    return bool(types) and isinstance(ex, types)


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


@functools.cache
def _build_trio_hook_adapters() -> dict[type[Any], Callable[[Any], Any]] | None:
    """Build per-instance AnyIO hook adapters lazily when running under Trio."""
    try:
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
    except ImportError:
        return None

    class _AnyIOBeforeRequestAdapter(AsyncBeforeRequestHook):
        def __init__(self, sync_hook: Any) -> None:
            self._sync_hook = sync_hook

        async def before_request(
            self, hook_ctx: Any, request: httpx.Request
        ) -> httpx.Request | Exception:
            return await anyio.to_thread.run_sync(
                self._sync_hook.before_request, hook_ctx, request
            )

    class _AnyIOAfterSuccessAdapter(AsyncAfterSuccessHook):
        def __init__(self, sync_hook: Any) -> None:
            self._sync_hook = sync_hook

        async def after_success(
            self, hook_ctx: Any, response: httpx.Response
        ) -> httpx.Response | Exception:
            return await anyio.to_thread.run_sync(
                self._sync_hook.after_success, hook_ctx, response
            )

    class _AnyIOAfterErrorAdapter(AsyncAfterErrorHook):
        def __init__(self, sync_hook: Any) -> None:
            self._sync_hook = sync_hook

        async def after_error(
            self,
            hook_ctx: Any,
            response: httpx.Response | None,
            error: Exception | None,
        ) -> tuple[httpx.Response | None, Exception | None] | Exception:
            return await anyio.to_thread.run_sync(
                self._sync_hook.after_error, hook_ctx, response, error
            )

    class _AnyIOAfterParseErrorAdapter(AsyncAfterParseErrorHook):
        def __init__(self, sync_hook: Any) -> None:
            self._sync_hook = sync_hook

        async def after_parse_error(
            self, hook_ctx: Any, response: httpx.Response, error: Exception
        ) -> Exception:
            return await anyio.to_thread.run_sync(
                self._sync_hook.after_parse_error, hook_ctx, response, error
            )

    return {
        SyncToAsyncBeforeRequestAdapter: _AnyIOBeforeRequestAdapter,
        SyncToAsyncAfterSuccessAdapter: _AnyIOAfterSuccessAdapter,
        SyncToAsyncAfterErrorAdapter: _AnyIOAfterErrorAdapter,
        SyncToAsyncAfterParseErrorAdapter: _AnyIOAfterParseErrorAdapter,
    }


def _ensure_trio_interactions_hooks(interactions_resource: Any) -> None:
    """Adapt `asyncio.to_thread` SDK hooks to AnyIO only under the `trio` backend."""
    if current_async_backend() != "trio":
        return
    adapters = _build_trio_hook_adapters()
    if adapters is None:
        warn_once(
            logger,
            "google-genai Interactions hook adapters could not be loaded; "
            "Trio execution may fail if the SDK invokes asyncio.to_thread.",
        )
        return

    sdk_config = getattr(interactions_resource, "sdk_configuration", None)
    async_hooks = (
        getattr(sdk_config, "__dict__", {}).get("_async_hooks")
        if sdk_config is not None
        else None
    )
    if async_hooks is None:
        return

    for attr_name in (
        "before_request_hooks",
        "after_success_hooks",
        "after_error_hooks",
        "after_parse_error_hooks",
    ):
        hooks = getattr(async_hooks, attr_name, None)
        if not isinstance(hooks, list):
            continue
        replaced: list[Any] = []
        for hook in hooks:
            factory = adapters.get(type(hook))
            sync_hook = getattr(hook, "_sync_hook", None)
            replaced.append(
                factory(sync_hook)
                if factory is not None and sync_hook is not None
                else hook
            )
        setattr(async_hooks, attr_name, replaced)


# ---------------------------------------------------------------------------
# Validation, Auto-Routing & Error Classification Helpers
# ---------------------------------------------------------------------------


def normalize_service_tier(service_tier: Any) -> str | None:
    """Normalize optional `service_tier` without restricting future server tiers."""
    if service_tier is None:
        return None
    if not isinstance(service_tier, str) or not service_tier.strip():
        raise ValueError(
            f"service_tier must be a non-empty string, got {service_tier!r}."
        )
    return service_tier.strip().lower()


def has_interactions_only_extra_body(config: GenerateConfig) -> bool:
    """Return True if `config.extra_body` enables an Interactions-only feature."""
    if not isinstance(config.extra_body, Mapping):
        return False
    for key in _AUTO_ROUTE_VALUE_KEYS:
        val = config.extra_body.get(key)
        if val is not None and val != "":
            return True
    for key in _AUTO_ROUTE_BOOL_TRUE_KEYS:
        if config.extra_body.get(key) is True:
            return True
    return False


def has_interactions_only_tool(
    tools: Sequence[ToolInfo], config: GenerateConfig | None = None
) -> bool:
    """Return True if any active internal tool requires the Interactions API."""
    if config is not None and config.internal_tools is False:
        return False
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


def _break_exception_cycle(ex: BaseException) -> None:
    """Break `__cause__`/`__context__` cycles left by `_gaos.utils.retries`.

    `google.genai._gaos.utils.retries.retry_async` wraps non-retryable exceptions
    with `raise PermanentError(ex) from ex` and then re-raises `e.inner`, which
    sets `ex.__context__ = PermanentError` and hangs `rich.traceback` extraction.
    """
    # `_gaos.utils.retries` attaches an internal `PermanentError` whose
    # `__cause__` points right back to `ex`; unwrap that synthetic sentinel.
    ctx = ex.__context__
    if (
        ctx is not None
        and type(ctx).__name__ == "PermanentError"
        and (ctx.__cause__ is ex or ctx.__context__ is ex)
    ):
        ex.__context__ = None
        ex.__suppress_context__ = True

    seen: set[int] = set()
    cur: BaseException | None = ex
    while cur is not None:
        seen.add(id(cur))
        if cur.__cause__ is not None and id(cur.__cause__) in seen:
            cur.__cause__ = None
        if cur.__context__ is not None and id(cur.__context__) in seen:
            cur.__context__ = None
            cur.__suppress_context__ = True
        nxt = (
            cur.__cause__
            if cur.__cause__ is not None
            else (None if cur.__suppress_context__ else cur.__context__)
        )
        cur = nxt


def _extract_error_code_and_message(
    body: Any, fallback_message: str | None = None
) -> tuple[str | None, str]:
    """Extract normalized `(code, message)` from an Interactions error body."""
    code: str | None = None
    message: str | None = None

    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping):
            raw_code = err.get("code")
            if raw_code is None or str(raw_code) == "":
                raw_code = err.get("status")
            if raw_code is not None and str(raw_code):
                code = str(raw_code)
            raw_msg = err.get("message")
            if isinstance(raw_msg, str) and raw_msg:
                message = raw_msg
        if code is None:
            raw_code = body.get("code")
            if raw_code is None or str(raw_code) == "":
                raw_code = body.get("status")
            if raw_code is not None and str(raw_code):
                code = str(raw_code)
        if message is None:
            raw_msg = body.get("message")
            if isinstance(raw_msg, str) and raw_msg:
                message = raw_msg

    return code, message or fallback_message or "Interactions API error"


def _classify_interactions_error_code(
    code: str | None, message: str | None
) -> tuple[bool, bool]:
    """Return `(retryable, rate_limit)` using exact canonical Interactions codes."""
    norm_code = (code or "").strip().lower()
    if (
        is_interactions_blocked_error(code, message)
        or is_interactions_context_overflow(code, message)
        or is_interactions_max_tokens_error(code)
    ):
        return False, False
    if norm_code in _NON_RETRYABLE_ERROR_CODES:
        return False, False
    if norm_code in _RATE_LIMIT_ERROR_CODES:
        return True, True
    if norm_code in _RETRYABLE_ERROR_CODES:
        if norm_code == "503" and "RESOURCE_EXHAUSTED" in (message or "").upper():
            return True, True
        return True, False
    return False, False


def _retry_after_from_status_error(ex: BaseException) -> float | None:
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
    if isinstance(ex, GoogleInteractionsError):
        return ex.status_code == 401 or (ex.code or "").strip().lower() in (
            "authentication",
            "unauthenticated",
            "401",
        )
    if _is_sdk_error(ex, "AuthenticationError"):
        return True
    if _is_sdk_error(ex, "APIStatusError"):
        return getattr(ex, "status_code", None) == 401
    return False


def should_retry_interactions_error(ex: BaseException) -> RetryDecision | None:
    """Classify retryability for Interactions API, continuation, and httpx errors."""
    if isinstance(ex, GoogleInteractionsError):
        if not ex.retryable:
            return RetryDecision.no()
        if ex.rate_limit:
            return RetryDecision.rate_limit(retry_after=ex.retry_after)
        return RetryDecision.transient(retry_after=ex.retry_after)

    cont_err = _sdk_continuation_error_type()
    if cont_err is not None and isinstance(ex, cont_err):
        cause = ex.__cause__
        if cause is None or isinstance(cause, TimeoutError):
            return RetryDecision.transient()
        nested = should_retry_interactions_error(cause)
        return nested if nested is not None else RetryDecision.transient()

    if _is_sdk_error(ex, "APIStatusError"):
        status = getattr(ex, "status_code", None)
        if not isinstance(status, int) or not is_retryable_http_status(status):
            return RetryDecision.no()
        retry_after = _retry_after_from_status_error(ex)
        if status == 429:
            return RetryDecision.rate_limit(retry_after=retry_after)
        msg = getattr(ex, "message", "") or ""
        body = getattr(ex, "body", "") or ""
        if status == 503 and "RESOURCE_EXHAUSTED" in f"{msg} {body}".upper():
            return RetryDecision.rate_limit(retry_after=retry_after)
        return RetryDecision.transient(retry_after=retry_after)

    if _is_sdk_error(ex, "APITimeoutError", "APIConnectionError"):
        return RetryDecision.transient()

    if _is_sdk_error(ex, "GeminiNextGenAPIClientError"):
        return RetryDecision.no()

    if isinstance(ex, _HTTPX_RETRYABLE_ERRORS):
        return RetryDecision.transient()

    return None


def _blocked_or_overflow_model_output(
    code: str | None,
    message: str,
    model_name: str,
) -> ModelOutput | None:
    """Convert a blocked or context-overflow error into a non-error `ModelOutput`."""
    if is_interactions_context_overflow(code, message):
        return ModelOutput.from_content(
            model_name,
            content=message,
            stop_reason="model_length",
        )
    if is_interactions_max_tokens_error(code):
        return ModelOutput.from_content(
            model_name,
            content="",
            stop_reason="max_tokens",
        )
    if is_interactions_blocked_error(code, message):
        norm_code = (code or "").strip().lower()
        category = (
            norm_code
            if norm_code
            and norm_code not in ("invalid_request", "invalid_argument", "400")
            else "safety"
        )
        stop_details = StopDetails(
            type=category,
            explanation=message,
            categories=[StopCategory(category=category)],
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
        )
    return None


def _handle_interactions_bad_request(
    ex: BaseException, model_name: str
) -> ModelOutput | Exception:
    """Map HTTP 400 Interactions refusals and context overflows to `ModelOutput`."""
    code, message = _extract_error_code_and_message(
        getattr(ex, "body", None), getattr(ex, "message", str(ex))
    )
    mapped = _blocked_or_overflow_model_output(code, message, model_name)
    if mapped is not None:
        return mapped
    return ex if isinstance(ex, Exception) else RuntimeError(str(ex))


def _check_failed_interaction(
    interaction: Any,
    model_name: str,
    *,
    first_hop_input_tokens: int | None = None,
    computer_use: bool = False,
    tools: list[ToolInfo] | None = None,
    is_continued: bool = False,
) -> ModelOutput | None:
    """Inspect a terminal interaction with `status == 'failed'`."""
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
        is_interactions_blocked_error(c, m)
        or is_interactions_context_overflow(c, m)
        or is_interactions_max_tokens_error(c)
        for c, m in entries
    ):
        # Never stamp failed interactions for stateful continuation.
        return interactions_model_output(
            serialized,
            model_name,
            first_hop_input_tokens=first_hop_input_tokens,
            computer_use=computer_use,
            tools=tools,
            is_stored=False,
            is_continued=is_continued,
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
        retryable = retryable or is_ret
        rate_limit = rate_limit or is_rl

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
        interaction_id=(
            interaction_id
            if isinstance(interaction_id, str) and interaction_id
            else None
        ),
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
        if merged.get("initial_input_tokens") is None and _is_int(
            merged.get("total_input_tokens")
        ):
            merged["initial_input_tokens"] = int(merged["total_input_tokens"])
        return merged

    merged = dict(accumulated)
    for field_name in _USAGE_INT_FIELDS:
        a_val = merged.get(field_name)
        b_val = hop_usage.get(field_name)
        if _is_int(a_val) or _is_int(b_val):
            merged[field_name] = (int(a_val) if _is_int(a_val) else 0) + (
                int(b_val) if _is_int(b_val) else 0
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
            if _is_int(cnt):
                by_key[k] += int(cnt)
        merged[list_field] = [{key_name: k, count_name: by_key[k]} for k in order]

    for extra_key, extra_val in hop_usage.items():
        if (
            extra_key in _USAGE_INT_FIELDS
            or extra_key in _USAGE_LIST_MERGE_KEYS
            or extra_key == "initial_input_tokens"
        ):
            continue
        existing = merged.get(extra_key)
        if _is_int(extra_val) and _is_int(existing):
            merged[extra_key] = int(existing) + int(extra_val)
        elif isinstance(extra_val, list) and isinstance(existing, list):
            merged[extra_key] = [*existing, *extra_val]
        elif isinstance(extra_val, Mapping) and isinstance(existing, Mapping):
            merged[extra_key] = {**existing, **extra_val}
        else:
            merged[extra_key] = extra_val

    return merged


def _usage_output_tokens(usage: Any) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    out = usage.get("total_output_tokens")
    thought = usage.get("total_thought_tokens")
    total = (int(out) if _is_int(out) else 0) + (
        int(thought) if _is_int(thought) else 0
    )
    return total if total > 0 else None


@dataclass
class _InteractionsStreamAccumulator:
    """Reconstructs complete Interactions steps, usage, and metadata from SSE."""

    on_hop_completed: Callable[[], None] | None = None
    all_steps: list[dict[str, Any]] = field(default_factory=list)
    hop_steps: dict[int, dict[str, Any]] = field(default_factory=dict)
    arg_buffers: dict[int, list[str]] = field(default_factory=dict)
    emitted_call_events: set[int] = field(default_factory=set)
    continuation_ids: list[str] = field(default_factory=list)
    accumulated_usage: dict[str, Any] | None = None
    first_hop_input_tokens: int | None = None
    latest_interaction_id: str | None = None
    latest_model: str | None = None
    latest_status: str | None = None
    latest_status_error: dict[str, Any] | None = None
    terminal_interaction: dict[str, Any] | None = None
    checkpoint_token: str | None = None
    checkpoint_usage: dict[str, Any] | None = None
    has_content_since_checkpoint: bool = False
    hop_count: int = 0

    def _record_interaction_id(self, interaction_id: Any) -> None:
        if isinstance(interaction_id, str) and interaction_id:
            self.latest_interaction_id = interaction_id
            if not self.continuation_ids or self.continuation_ids[-1] != interaction_id:
                self.continuation_ids.append(interaction_id)

    def _finalize_step(self, index: int) -> dict[str, Any] | None:
        step = self.hop_steps.get(index)
        if step is None:
            return None
        chunks = self.arg_buffers.pop(index, None)
        if chunks is not None:
            raw_args = "".join(chunks)
            if raw_args.strip() == "":
                if not step.get("arguments"):
                    step["arguments"] = {}
            else:
                try:
                    parsed = json.loads(raw_args)
                except json.JSONDecodeError:
                    step[RAW_TOOL_ARGUMENTS_KEY] = raw_args
                else:
                    if isinstance(parsed, dict):
                        step["arguments"] = parsed
                    else:
                        step[RAW_TOOL_ARGUMENTS_KEY] = raw_args
        return step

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
        self.emitted_call_events.clear()

    def _build_terminal_from_error(
        self,
        *,
        status: str,
        code: str | None,
        message: str,
    ) -> dict[str, Any]:
        """Materialize a terminal failed interaction preserving prior streamed steps."""
        self._flush_hop_steps()
        terminal: dict[str, Any] = {
            "status": status,
            "steps": list(self.all_steps),
            "errors": [
                {
                    **({"code": code} if code else {}),
                    "message": message,
                }
            ],
        }
        if self.latest_interaction_id:
            terminal["id"] = self.latest_interaction_id
        if self.latest_model:
            terminal["model"] = self.latest_model
        if self.accumulated_usage is not None:
            terminal["usage"] = self.accumulated_usage
        if len(self.continuation_ids) > 1 or (
            self.hop_count > 1 and self.continuation_ids
        ):
            terminal["continuation_ids"] = list(self.continuation_ids)
        return terminal

    def finalize_on_eof(self) -> dict[str, Any] | None:
        """Return a terminal dict on stream EOF, or materialize terminal status_update."""
        if self.terminal_interaction is not None:
            return self.terminal_interaction
        if self.latest_status in ("failed", "cancelled"):
            err_code, err_msg = _extract_error_code_and_message(
                {"error": self.latest_status_error}
                if isinstance(self.latest_status_error, Mapping)
                else {},
                f"Interaction stream ended with status='{self.latest_status}'.",
            )
            if self.latest_status == "failed" and (
                is_interactions_blocked_error(err_code, err_msg)
                or is_interactions_context_overflow(err_code, err_msg)
                or is_interactions_max_tokens_error(err_code)
            ):
                self.terminal_interaction = self._build_terminal_from_error(
                    status="failed", code=err_code, message=err_msg
                )
                return self.terminal_interaction
            retryable, rate_limit = _classify_interactions_error_code(err_code, err_msg)
            raise GoogleInteractionsError(
                err_msg,
                code=err_code or self.latest_status,
                retryable=retryable,
                rate_limit=rate_limit,
                interaction_id=self.latest_interaction_id,
                body=self.latest_status_error
                or {"status": self.latest_status, "message": err_msg},
            )
        return None

    async def process_event(self, event: Any) -> None:
        raw = serialize_interactions_obj(event)
        if not isinstance(raw, dict):
            report_model_stream_progress()
            return

        event_type = str(raw.get("event_type") or "")

        if event_type == "interaction.created":
            if (
                self.checkpoint_token is not None
                and not self.has_content_since_checkpoint
            ):
                # Resumed from a mid-hop `interaction.status_update` checkpoint:
                # the server sends only post-checkpoint steps on the new leg, so
                # commit pre-checkpoint steps and usage into the accumulated run.
                had_pre_checkpoint = bool(
                    self.hop_steps or self.arg_buffers or self.checkpoint_usage
                )
                self._flush_hop_steps()
                if had_pre_checkpoint:
                    self.hop_count += 1
                    if isinstance(self.checkpoint_usage, dict):
                        if self.hop_count == 1 and self.first_hop_input_tokens is None:
                            self.first_hop_input_tokens = (
                                interactions_usage_input_context_tokens(
                                    self.checkpoint_usage
                                )
                            )
                        self.accumulated_usage = _merge_usage_dicts(
                            self.accumulated_usage, self.checkpoint_usage
                        )
                self.checkpoint_token = None
                self.checkpoint_usage = None
                self.has_content_since_checkpoint = False
                if self.on_hop_completed is not None:
                    self.on_hop_completed()
                report_model_stream_start()
            elif self.hop_steps or self.arg_buffers:
                # Uncheckpointed stream restart: discard uncommitted partial state.
                self.hop_steps.clear()
                self.arg_buffers.clear()
                self.emitted_call_events.clear()
                self.checkpoint_token = None
                self.checkpoint_usage = None
                self.has_content_since_checkpoint = False
                await report_model_stream_restart()
            inter = raw.get("interaction")
            if isinstance(inter, dict):
                self._record_interaction_id(inter.get("id"))
                if isinstance(inter.get("model"), str) and inter["model"]:
                    self.latest_model = inter["model"]
                if isinstance(inter.get("status"), str) and inter["status"]:
                    self.latest_status = inter["status"].strip().lower()
            report_model_stream_progress()
            return

        if event_type == "interaction.status_update":
            self._record_interaction_id(raw.get("interaction_id"))
            status = raw.get("status")
            if isinstance(status, str) and status.strip():
                self.latest_status = status.strip().lower()
            err = raw.get("error")
            if isinstance(err, dict):
                self.latest_status_error = err
            status_usage = raw.get("usage")
            ckpt_token = raw.get("continuation_token")
            if isinstance(ckpt_token, str) and ckpt_token.strip():
                self.checkpoint_token = ckpt_token.strip()
                self.has_content_since_checkpoint = False
                self.checkpoint_usage = (
                    dict(status_usage) if isinstance(status_usage, dict) else None
                )
            elif (
                self.checkpoint_token is not None
                and not self.has_content_since_checkpoint
                and isinstance(status_usage, dict)
            ):
                self.checkpoint_usage = dict(status_usage)
            report_model_stream_progress(_usage_output_tokens(status_usage))
            return

        if event_type == "step.start":
            self.has_content_since_checkpoint = True
            index = raw.get("index")
            step = raw.get("step")
            if _is_int(index) and isinstance(step, dict):
                idx = int(index)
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
                self.hop_steps[idx] = step_copy
            report_model_stream_progress()
            return

        if event_type == "step.delta":
            self.has_content_since_checkpoint = True
            index = raw.get("index")
            delta = raw.get("delta")
            if _is_int(index) and isinstance(delta, dict):
                await self._apply_delta(int(index), delta)
            else:
                report_model_stream_progress()
            return

        if event_type == "step.stop":
            self.has_content_since_checkpoint = True
            index = raw.get("index")
            if _is_int(index):
                idx = int(index)
                step = self._finalize_step(idx)
                if (
                    step is not None
                    and step.get("type") == "function_call"
                    and idx not in self.emitted_call_events
                    and model_stream_requested()
                ):
                    # Emit tool-call stream notification for zero-arg calls with no delta.
                    self.emitted_call_events.add(idx)
                    call_id = (
                        step.get("id") if isinstance(step.get("id"), str) else None
                    )
                    fn_name = (
                        step.get("name") if isinstance(step.get("name"), str) else None
                    )
                    args = step.get("arguments")
                    args_str = (
                        json.dumps(args, ensure_ascii=False)
                        if isinstance(args, dict)
                        else "{}"
                    )
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=args_str,
                        )
                    )
                    return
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
                if self.hop_count == 1 and self.first_hop_input_tokens is None:
                    self.first_hop_input_tokens = (
                        interactions_usage_input_context_tokens(hop_usage)
                    )
                self.accumulated_usage = _merge_usage_dicts(
                    self.accumulated_usage, hop_usage
                )
            report_model_stream_progress(
                _usage_output_tokens(self.accumulated_usage or hop_usage)
            )

            self.checkpoint_token = None
            self.checkpoint_usage = None
            self.has_content_since_checkpoint = False

            status = str(inter_dict.get("status") or "").strip().lower()
            self.latest_status = status or self.latest_status
            if status == "requires_continuation":
                if self.on_hop_completed is not None:
                    self.on_hop_completed()
                report_model_stream_start()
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

        if event_type in ("error", "interaction.failed", "interaction.cancelled"):
            err_obj = raw.get("error")
            code, message = _extract_error_code_and_message(
                {"error": err_obj} if isinstance(err_obj, Mapping) else raw,
                "Interactions SSE stream error",
            )
            if (
                is_interactions_blocked_error(code, message)
                or is_interactions_context_overflow(code, message)
                or is_interactions_max_tokens_error(code)
            ):
                self.terminal_interaction = self._build_terminal_from_error(
                    status="failed", code=code, message=message
                )
                return
            retryable, rate_limit = _classify_interactions_error_code(code, message)
            raise GoogleInteractionsError(
                message,
                code=code or "api_error",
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
            if isinstance(delta.get("id"), str) and delta["id"]:
                step["id"] = delta["id"]
            if isinstance(delta.get("signature"), str) and delta["signature"]:
                step["signature"] = delta["signature"]
            raw_args = delta.get("arguments")
            call_id = step.get("id") if isinstance(step.get("id"), str) else None
            fn_name = step.get("name") if isinstance(step.get("name"), str) else None
            if isinstance(raw_args, str):
                self.arg_buffers.setdefault(index, []).append(raw_args)
                self.emitted_call_events.add(index)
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
                self.emitted_call_events.add(index)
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
                # Merge consecutive chunked inline deltas when flagged via `chunk_index`
                # or when a subsequent delta supplies continuation bytes without `uri`.
                if (
                    content_list
                    and isinstance(content_list[-1], dict)
                    and content_list[-1].get("type") == delta_type
                    and isinstance(content_list[-1].get("data"), str)
                    and isinstance(media_item.get("data"), str)
                    and "uri" not in media_item
                    and _is_int(media_item.get("chunk_index"))
                    and int(media_item["chunk_index"]) > 0
                ):
                    content_list[-1]["data"] = (
                        content_list[-1]["data"] + media_item["data"]
                    )
                else:
                    media_item.pop("chunk_index", None)
                    content_list.append(media_item)
            report_model_stream_progress()
            return

        else:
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
    *,
    on_hop_completed: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], int | None, bool]:
    """Execute a streaming Interactions call; return `(interaction, first_hop_in, continued)`."""
    report_model_stream_start()
    accumulator = _InteractionsStreamAccumulator(on_hop_completed=on_hop_completed)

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

    terminal = accumulator.finalize_on_eof()
    if terminal is None:
        raise GoogleInteractionsError(
            "Streaming Interactions response ended without a terminal interaction.completed event.",
            code="stream_incomplete",
            retryable=True,
            interaction_id=accumulator.latest_interaction_id,
        )

    is_continued = accumulator.hop_count > 1
    first_hop_in = accumulator.first_hop_input_tokens if is_continued else None
    return terminal, first_hop_in, is_continued


# ---------------------------------------------------------------------------
# Background Polling & Shielded Cancellation
# ---------------------------------------------------------------------------


def _is_retryable_poll_error(ex: BaseException) -> bool:
    """Return True for transient transport, rate-limit, or 5xx errors during `get`."""
    if isinstance(ex, _HTTPX_RETRYABLE_ERRORS):
        return True
    if _is_sdk_error(
        ex,
        "APIConnectionError",
        "APITimeoutError",
        "RateLimitError",
        "InternalServerError",
    ):
        return True
    if _is_sdk_error(ex, "APIStatusError"):
        status = getattr(ex, "status_code", None)
        return isinstance(status, int) and is_retryable_http_status(status)
    return False


async def _cancel_interaction_best_effort(
    interactions_resource: Any,
    interaction_id: str,
    poll_headers: dict[str, str] | None,
) -> None:
    """Best-effort shielded cancel so failed or aborted background runs don't linger."""
    with anyio.move_on_after(5, shield=True):
        try:
            kwargs: dict[str, Any] = {}
            if poll_headers:
                kwargs["extra_headers"] = poll_headers
            await interactions_resource.cancel(interaction_id, **kwargs)
        except BaseException as cancel_ex:
            logger.debug(
                f"Best-effort cancel for background interaction {interaction_id} failed: {cancel_ex}"
            )


async def _wait_for_background_interaction(
    interactions_resource: Any,
    interaction: Any,
    model_name: str,
    *,
    poll_headers: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> Any:
    """Poll `interactions.get(id)` until terminal status; cancel on abort or failure."""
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

    if status not in _NON_TERMINAL_STATUSES or not interaction_id:
        return interaction

    @retry(
        wait=wait_exponential_jitter(initial=1, max=30),
        stop=stop_after_attempt(6) | stop_after_delay(120),
        retry=retry_if_exception(_is_retryable_poll_error),
        reraise=True,
        before_sleep=log_httpx_retry_attempt(f"background polling: {model_name}"),
    )
    async def poll_once(target_id: str) -> Any:
        with polling():
            if poll_headers:
                return await interactions_resource.get(
                    target_id, extra_headers=poll_headers
                )
            return await interactions_resource.get(target_id)

    async def _poll_loop() -> Any:
        nonlocal status
        poll_index = 0
        current = interaction
        while status in _NON_TERMINAL_STATUSES:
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

    try:
        if timeout_seconds is not None and timeout_seconds > 0:
            with anyio.fail_after(timeout_seconds):
                return await _poll_loop()
        return await _poll_loop()
    except BaseException:
        await _cancel_interaction_best_effort(
            interactions_resource, interaction_id, poll_headers
        )
        raise


# ---------------------------------------------------------------------------
# Extra-Body Merging & Chain Scope Helpers
# ---------------------------------------------------------------------------


def _build_chain_scope(client: Client, model_name: str) -> str:
    """Build a non-secret scope string binding stateful chains to model + endpoint."""
    api_client = getattr(client, "_api_client", None)
    http_opts = getattr(api_client, "_http_options", None)
    base_url = getattr(http_opts, "base_url", None) or ""
    project = getattr(api_client, "project", None) or ""
    location = getattr(api_client, "location", None) or ""
    backend = "vertex" if bool(getattr(client, "vertexai", False)) else "gemini"
    return f"{backend}|{model_name}|{project}|{location}|{base_url}"


def _merge_extra_generation_config(
    base_gen_cfg: dict[str, Any], extra_gen_cfg: Any
) -> dict[str, Any]:
    """Merge caller `extra_body['generation_config']` without clobbering Inspect keys."""
    if not isinstance(extra_gen_cfg, Mapping):
        return base_gen_cfg
    merged = dict(base_gen_cfg)
    ignored = sorted(k for k in extra_gen_cfg if k in merged)
    if ignored:
        warn_once(
            logger,
            f"extra_body.generation_config fields {ignored} are set by Inspect "
            "and are not overridden.",
        )
    for k, v in extra_gen_cfg.items():
        if k not in merged and v is not None:
            merged[str(k)] = v
    return merged


def _split_extra_body(
    extra_body: Mapping[str, Any],
    *,
    is_agent: bool,
    extra_body_filter: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split `extra_body` into `(direct_create_kwargs, passthrough_extra_body)`."""
    ignored = sorted(
        k
        for k in extra_body
        if k in _INSPECT_OWNED_EXTRA_BODY_KEYS and not (is_agent and k == "model")
    )
    if is_agent and "model" in extra_body:
        ignored = sorted({*ignored, "model"})
    if ignored:
        warn_once(
            logger,
            f"extra_body fields {ignored} are set by Inspect and are not sent as given.",
        )

    direct: dict[str, Any] = {}
    passthrough: dict[str, Any] = {}
    for k, v in extra_body.items():
        if k in _INSPECT_OWNED_EXTRA_BODY_KEYS:
            continue
        if k in _DIRECT_CREATE_EXTRA_BODY_KEYS:
            if v is not None:
                direct[k] = v
        elif k not in _CONSUMED_EXTRA_BODY_KEYS:
            passthrough[k] = v

    if extra_body_filter is not None and passthrough:
        passthrough = extra_body_filter(passthrough)

    return direct, passthrough


# ---------------------------------------------------------------------------
# Main Provider Entry Point
# ---------------------------------------------------------------------------


@functools.cache
def _verify_interactions_sdk_version() -> None:
    """Require `google-genai>=3.6.0` for Interactions API continuation fixes."""
    from inspect_ai._util.version import verify_required_version

    verify_required_version("Google Interactions API", "google-genai", "3.6.0")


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
    explicit_safety_settings: Sequence[
        SafetySettingDict | SafetySetting | Mapping[str, Any]
    ] = (),
    interactions_store: bool | None,
    background: bool | None,
    service_tier: str | None,
    streaming: bool | None,
    extra_body_filter: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[ModelOutput | Exception, ModelCall]:
    """Generate a `ModelOutput` using Google's Gemini Interactions API."""
    _verify_interactions_sdk_version()

    extra_body: dict[str, Any] = (
        dict(config.extra_body) if isinstance(config.extra_body, Mapping) else {}
    )

    agent_name: str | None = None
    if "agent" in extra_body and extra_body["agent"] is not None:
        raw_agent = extra_body["agent"]
        if not isinstance(raw_agent, str) or not raw_agent.strip():
            raise ValueError(
                f"extra_body.agent must be a non-empty string, got {raw_agent!r}."
            )
        agent_name = raw_agent.strip()
    is_agent = agent_name is not None

    effective_store_arg = interactions_store
    if effective_store_arg is None and "store" in extra_body:
        raw_store = extra_body["store"]
        if isinstance(raw_store, bool):
            effective_store_arg = raw_store
        elif raw_store is not None:
            raise ValueError(f"extra_body.store must be a boolean, got {raw_store!r}.")

    effective_background_arg = background
    if effective_background_arg is None and "background" in extra_body:
        raw_bg = extra_body["background"]
        if isinstance(raw_bg, bool):
            effective_background_arg = raw_bg
        elif raw_bg is not None:
            raise ValueError(
                f"extra_body.background must be a boolean, got {raw_bg!r}."
            )

    if effective_background_arg is True and effective_store_arg is False:
        raise ValueError(
            "Interactions API background=True requires store=True "
            "(cannot combine background=True with interactions_store=False)."
        )

    effective_service_tier = normalize_service_tier(service_tier)
    if effective_service_tier is None and "service_tier" in extra_body:
        effective_service_tier = normalize_service_tier(extra_body["service_tier"])

    explicit_prev_id: str | None = None
    if "previous_interaction_id" in extra_body:
        raw_prev = extra_body["previous_interaction_id"]
        if isinstance(raw_prev, str) and raw_prev:
            explicit_prev_id = raw_prev
        elif raw_prev is not None and raw_prev != "":
            raise ValueError(
                "extra_body.previous_interaction_id must be a string, "
                f"got {raw_prev!r}."
            )

    if effective_store_arg is False and explicit_prev_id is not None:
        raise ValueError(
            "Interactions API cannot combine store=False with previous_interaction_id."
        )

    target_name = agent_name or model_name
    chain_scope = _build_chain_scope(client, target_name)

    # Resolve stateful chaining when store=True or explicit previous_interaction_id.
    candidate_prev_id: str | None = None
    resumed_from_index: int | None = None
    if explicit_prev_id is not None:
        chain_slice = resolve_stateful_chain(
            input,
            explicit_previous_interaction_id=explicit_prev_id,
            chain_scope=chain_scope,
        )
        candidate_prev_id = chain_slice.previous_interaction_id
        resumed_from_index = chain_slice.resumed_from_index
    elif effective_store_arg is True:
        chain_slice = resolve_stateful_chain(input, chain_scope=chain_scope)
        candidate_prev_id = chain_slice.previous_interaction_id
        resumed_from_index = chain_slice.resumed_from_index

    input_steps = interactions_input_steps(
        input,
        model_info,
        previous_interaction_id=candidate_prev_id,
        resumed_from_index=resumed_from_index,
    )

    resolved_store = resolve_store_mode(
        interactions_store=effective_store_arg,
        background=effective_background_arg,
        previous_interaction_id=candidate_prev_id,
        is_agent=is_agent,
    )

    wire_tools = interactions_tools(tools, model_info, config) if tools else []
    # When tool_choice == "none" and only built-in server tools were declared,
    # omit tools entirely so built-in tools are not invoked.
    if (
        tool_choice == "none"
        and wire_tools
        and not any(t.get("type") == "function" for t in wire_tools)
    ):
        wire_tools = []
    has_computer_use = any(t.get("type") == "computer_use" for t in wire_tools)

    cfg_params = interactions_generation_config(
        config,
        tools,
        tool_choice,
        model_info,
        wire_tools=wire_tools,
    )
    gen_config = _merge_extra_generation_config(
        cfg_params.generation_config, extra_body.get("generation_config")
    )
    if is_agent and gen_config:
        # Agents reject model generation_config; drop default thinking_summaries
        # silently and warn once if caller set explicit generation parameters.
        explicit_agent_gen = sorted(k for k in gen_config if k != "thinking_summaries")
        if explicit_agent_gen:
            warn_once(
                logger,
                f"Interactions API agent requests do not accept generation_config "
                f"fields {explicit_agent_gen}; omitting generation_config.",
            )
        gen_config = {}

    # Explicit `extra_body["safety_settings"]` replaces provider defaults (including `[]`).
    if "safety_settings" in extra_body and extra_body["safety_settings"] is not None:
        raw_extra_safety = extra_body["safety_settings"]
        if isinstance(raw_extra_safety, (Sequence, Mapping)) and not isinstance(
            raw_extra_safety, str
        ):
            wire_safety = interactions_safety_settings(raw_extra_safety)
        else:
            raise ValueError(
                "extra_body.safety_settings must be a list or dict, "
                f"got {type(raw_extra_safety).__name__}."
            )
    elif is_agent:
        # Omit implicit model defaults in agent mode while forwarding any
        # explicit caller `-M safety_settings` overrides.
        wire_safety = (
            interactions_safety_settings(explicit_safety_settings)
            if explicit_safety_settings
            else []
        )
    else:
        wire_safety = interactions_safety_settings(safety_settings)

    # Resolve streaming: explicit `streaming=True` is honored (including with
    # `background=True` or `service_tier="deferred"`); background and deferred
    # suppress only implicit UI auto-streaming when `streaming is None`.
    if streaming is True:
        use_stream = True
    elif (
        streaming is False
        or resolved_store.background
        or effective_service_tier == "deferred"
    ):
        use_stream = False
    else:
        use_stream = model_stream_requested()

    direct_extra, passthrough_extra = _split_extra_body(
        extra_body,
        is_agent=is_agent,
        extra_body_filter=extra_body_filter,
    )

    request_body: dict[str, Any] = {"input": input_steps.steps}
    if is_agent:
        request_body["agent"] = agent_name
    else:
        request_body["model"] = model_name
    if resolved_store.store is not None:
        request_body["store"] = resolved_store.store
    if input_steps.system_instruction:
        request_body["system_instruction"] = input_steps.system_instruction
    if wire_tools:
        request_body["tools"] = wire_tools
    if gen_config:
        request_body["generation_config"] = gen_config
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
    for k, v in direct_extra.items():
        if k != "agent":
            request_body[k] = v

    interactions_resource = client.aio.interactions
    _ensure_trio_interactions_hooks(interactions_resource)

    with http_hooks.request() as request_id:
        user_headers = dict(config.extra_headers) if config.extra_headers else {}
        extra_headers = {HttpHooks.REQUEST_ID_HEADER: request_id, **user_headers}
        accumulated_time = 0.0

        def _record_hop_boundary() -> None:
            nonlocal accumulated_time
            accumulated_time += http_hooks.restart_request(request_id)

        def _finish_request_time() -> float:
            return accumulated_time + http_hooks.end_request(request_id)

        # For unary auto-continuation, separate completed POST legs cleanly so a
        # continuation request is never counted as an HTTP retry.
        unary_hook_list: list[Any] | None = None
        async_httpx = getattr(
            getattr(client, "_api_client", None), "_async_httpx_client", None
        )
        event_hooks = getattr(async_httpx, "event_hooks", None)

        async def _unary_leg_hook(response: Any) -> None:
            req = getattr(response, "request", None)
            headers = getattr(req, "headers", None)
            status_code = getattr(response, "status_code", 0)
            if (
                not use_stream
                and getattr(req, "method", None) == "POST"
                and isinstance(headers, Mapping)
                and headers.get(HttpHooks.REQUEST_ID_HEADER) == request_id
                and isinstance(status_code, int)
                and 200 <= status_code < 300
            ):
                _record_hop_boundary()

        if (
            not use_stream
            and not resolved_store.background
            and isinstance(event_hooks, Mapping)
            and isinstance(event_hooks.get("response"), list)
        ):
            unary_hook_list = event_hooks["response"]
            unary_hook_list.append(_unary_leg_hook)

        logged_request = redact_interactions_mcp_tools(
            dict(request_body) | passthrough_extra
        )
        model_call = set_active_model_event_call(
            request=logged_request,
            filter=interactions_model_call_filter,
        )

        create_kwargs = dict(request_body)
        if passthrough_extra:
            create_kwargs["extra_body"] = passthrough_extra

        first_hop_input_tokens: int | None = None
        stream_continued = False
        try:
            if use_stream:
                (
                    raw_response,
                    first_hop_input_tokens,
                    stream_continued,
                ) = await _generate_interactions_stream(
                    interactions_resource,
                    create_kwargs,
                    extra_headers=extra_headers,
                    on_hop_completed=_record_hop_boundary,
                )
                if resolved_store.background or is_agent:
                    polled_response = await _wait_for_background_interaction(
                        interactions_resource,
                        raw_response,
                        target_name,
                        poll_headers=user_headers or None,
                        timeout_seconds=float(config.timeout)
                        if config.timeout is not None
                        else None,
                    )
                    if polled_response is not raw_response:
                        raw_response = polled_response
                        first_hop_input_tokens = None
                        stream_continued = False
            elif resolved_store.background or is_agent:
                raw_response = await interactions_resource.create(
                    **create_kwargs,
                    extra_headers=extra_headers,
                )
                raw_response = await _wait_for_background_interaction(
                    interactions_resource,
                    raw_response,
                    target_name,
                    poll_headers=user_headers or None,
                    timeout_seconds=float(config.timeout)
                    if config.timeout is not None
                    else None,
                )
            else:
                raw_response = await interactions_resource.create(
                    **create_kwargs,
                    extra_headers=extra_headers,
                    automatic_continuation=True,
                )
        except anyio.get_cancelled_exc_class():
            raise
        except Exception as ex:
            _break_exception_cycle(ex)
            elapsed = _finish_request_time()
            if _is_sdk_error(ex, "BadRequestError"):
                body = getattr(ex, "body", None)
                err_payload: Any = (
                    body
                    if body is not None
                    else {
                        "error": {
                            "message": str(getattr(ex, "message", ex)),
                            "code": getattr(ex, "status_code", 400),
                        }
                    }
                )
                model_call.set_error(as_error_response(err_payload), elapsed)
                return _handle_interactions_bad_request(ex, target_name), model_call

            if _is_sdk_error(ex, "RateLimitError"):
                body = getattr(ex, "body", None)
                msg = str(getattr(ex, "message", ex) or "")
                err_payload = (
                    body
                    if body is not None
                    else {
                        "error": {
                            "message": msg,
                            "code": getattr(ex, "status_code", 429),
                        }
                    }
                )
                model_call.set_error(as_error_response(err_payload), elapsed)
                if "quota" in msg.lower() and "limit: 0" in msg.lower():
                    return RuntimeError(msg), model_call
                raise

            if (
                _is_sdk_error(ex, "APIStatusError")
                and getattr(ex, "body", None) is not None
            ):
                err_payload = getattr(ex, "body")
            elif isinstance(ex, GoogleInteractionsError) and ex.body is not None:
                err_payload = ex.body
            else:
                err_payload = {"error": {"type": type(ex).__name__, "message": str(ex)}}
            model_call.set_error(as_error_response(err_payload), elapsed)
            raise
        finally:
            if unary_hook_list is not None and _unary_leg_hook in unary_hook_list:
                unary_hook_list.remove(_unary_leg_hook)

        serialized_response = serialize_interactions_obj(raw_response)

        try:
            failed_output = _check_failed_interaction(
                serialized_response,
                target_name,
                first_hop_input_tokens=first_hop_input_tokens,
                computer_use=has_computer_use,
                tools=tools,
                is_continued=stream_continued,
            )
        except GoogleInteractionsError as ex:
            model_call.set_error(
                as_error_response(
                    ex.body if ex.body is not None else {"error": {"message": str(ex)}}
                ),
                _finish_request_time(),
            )
            raise

        model_call.set_response(
            cast(dict[str, Any], serialized_response)
            if isinstance(serialized_response, dict)
            else {"response": serialized_response},
            _finish_request_time(),
        )

        if failed_output is not None:
            return failed_output, model_call

        was_stored = resolved_store.store is not False
        output = interactions_model_output(
            serialized_response,
            target_name,
            first_hop_input_tokens=first_hop_input_tokens,
            computer_use=has_computer_use,
            tools=tools,
            is_stored=was_stored,
            prior_messages=input,
            chain_scope=chain_scope,
            is_continued=stream_continued,
        )
        return output, model_call
