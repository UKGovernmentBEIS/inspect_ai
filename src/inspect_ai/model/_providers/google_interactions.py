"""Provider execution layer for Google's Gemini Interactions API.

Mirrors `openai_responses.py` for Google's Interactions API across both the
Gemini Developer API (`google/<model>`) and Vertex AI (`google/vertex/<model>`):
- Stateless (`store=False`) and verified stateful (`interactions_store=True` /
  `previous_interaction_id`) execution
- SSE streaming with per-step accumulation, checkpoint resume handling, and
  multi-hop continuation merging
- Background and agent polling (`interactions.get`) with shielded cancellation
  only on caller cancellation or deadline expiry
- On-demand Trio hook adaptation (loaded only under the `trio` async backend)
- Continuation-aware error unwrapping, billing preservation, and retry classification
"""

from __future__ import annotations

import functools
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from logging import getLogger
from typing import Any, NamedTuple

import anyio
import httpx
from google.genai import Client
from google.genai._interactions_errors import (  # noqa: PLC2701  # google-genai does not publicly export the error classes raised by client.aio.interactions; needed to classify retries, auth failures, and refusals
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    GeminiNextGenAPIClientError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
)
from google.genai.types import SafetySetting, SafetySettingDict
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from inspect_ai._sentinel._sidecar._act import judged_before_next_request
from inspect_ai._sentinel._sidecar._call import INSPECT_HEADERS
from inspect_ai._sentinel._sidecar._lookup import request_result
from inspect_ai._sentinel._sidecar._received import (
    asking_between_requests,
    current_receiving,
    report_continued,
    report_earlier_usage,
)
from inspect_ai._util._async import current_async_backend
from inspect_ai._util.http import (
    is_retryable_http_status,
    parse_retry_after,
    parse_retry_after_from_exception,
)
from inspect_ai._util.httpx import log_httpx_retry_attempt
from inspect_ai._util.logger import warn_once
from inspect_ai._util.redact import redact_url
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.model._chat_message import ChatMessage, ChatMessageAssistant
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._model_call import ModelCall, as_error_response
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    StopCategory,
    StopDetails,
)
from inspect_ai.model._stream import (
    report_model_stream_progress,
    report_model_stream_start,
)
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.tool._mcp._remote import redact_interactions_mcp_tools
from inspect_ai.tool._tool_info import REDACTED
from inspect_ai.util._limit import usage_reported

from ._google_batch import normalize_google_key
from ._google_interactions_chain import (
    build_chain_scope,
    resolve_stateful_chain,
    resolve_store_mode,
)
from ._google_interactions_common import (
    DEFAULT_INTERACTIONS_SAFETY_SETTINGS,
    GoogleInteractionsError,
    InteractionsModelInfo,
    classify_interactions_error_code,
    extract_error_code_and_message,
    extract_error_usage,
    interactions_model_call_filter,
    is_convertible_interactions_error,
    is_interactions_blocked_error,
    is_interactions_context_overflow,
    is_interactions_max_tokens_error,
    is_output_step,
    is_zero_quota_error,
    normalize_service_tier,
    serialize_interactions_obj,
)
from ._google_interactions_input import (
    interactions_generation_config,
    interactions_input_steps,
    interactions_safety_settings,
    interactions_tools,
)
from ._google_interactions_output import (
    _collect_error_entries,
    interactions_model_output,
    interactions_usage_input_context_tokens,
    interactions_usage_to_model_usage,
)
from ._google_interactions_stream import (
    InteractionsStreamAccumulator,
    StreamResult,
    merge_usage_dicts,
)
from .util.hooks import HttpHooks, polling

logger = getLogger(__name__)

_DIRECT_CREATE_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "agent",
        "agent_config",
        "cached_content",
        "environment",
        "labels",
        "response_mime_type",
        "response_modalities",
        "webhook_config",
    }
)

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

_INSPECT_OWNED_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    {
        "model",
        "input",
        "system_instruction",
        "tools",
        "response_format",
        "stream",
        "continuation_token",
    }
)
_NORMALIZED_INSPECT_OWNED_EXTRA_BODY_KEYS: frozenset[str] = frozenset(
    normalize_google_key(k) for k in _INSPECT_OWNED_EXTRA_BODY_KEYS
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


class _BackgroundPollTimeoutError(GoogleInteractionsError, TimeoutError):
    """Non-retryable timeout raised after cancelling an expired background poll."""

    def __init__(self, message: str, *, interaction_id: str) -> None:
        super().__init__(
            message,
            code="deadline_exceeded",
            retryable=False,
            interaction_id=interaction_id,
        )


class UnwrappedContinuationError(NamedTuple):
    """Unwrapped root cause and partial continuation metadata."""

    root: BaseException
    partial_interaction: dict[str, Any] | None
    is_continuation: bool


class _ExtraBodySplit(NamedTuple):
    direct: dict[str, Any]
    passthrough: dict[str, Any]


# ---------------------------------------------------------------------------
# Lazy SDK Error & Trio Hook Helpers
# ---------------------------------------------------------------------------


@functools.cache
def _sdk_continuation_error_type() -> type[BaseException] | None:
    try:
        from google.genai.errors import ContinuationInterruptedError

        return ContinuationInterruptedError
    except ImportError:
        return None


def _unwrap_continuation_error(ex: BaseException) -> UnwrappedContinuationError:
    """Unwrap nested `ContinuationInterruptedError` wrappers to the underlying cause."""
    cont_err = _sdk_continuation_error_type()
    if cont_err is None or not isinstance(ex, cont_err):
        return UnwrappedContinuationError(ex, None, False)

    seen: set[int] = set()
    cur: BaseException = ex
    partial: dict[str, Any] | None = None

    while isinstance(cur, cont_err) and id(cur) not in seen:
        seen.add(id(cur))
        if partial is None:
            raw_partial = getattr(cur, "partial_interaction", None)
            if raw_partial is not None:
                serialized = serialize_interactions_obj(raw_partial)
                if isinstance(serialized, dict):
                    partial = serialized
        cause = cur.__cause__
        if cause is None or id(cause) in seen:
            break
        cur = cause

    return UnwrappedContinuationError(cur, partial, True)


@functools.cache
def _build_trio_hook_adapters() -> dict[type[Any], Callable[[Any], Any]] | None:
    """Build per-instance AnyIO hook adapters lazily when running under Trio."""
    try:
        from google.genai._gaos._hooks.adapters import (  # noqa: PLC2701  # google-genai's Interactions hook adapters call asyncio.to_thread with no public hook API; needed to swap in AnyIO adapters under Trio
            SyncToAsyncAfterErrorAdapter,
            SyncToAsyncAfterParseErrorAdapter,
            SyncToAsyncAfterSuccessAdapter,
            SyncToAsyncBeforeRequestAdapter,
        )
    except ImportError:
        return None

    class _AnyIOBeforeRequestAdapter:
        def __init__(self, sync_hook: Any) -> None:
            self.sync_hook = sync_hook

        async def before_request(
            self, hook_ctx: Any, request: httpx.Request
        ) -> httpx.Request | Exception:
            return await anyio.to_thread.run_sync(
                self.sync_hook.before_request, hook_ctx, request
            )

    class _AnyIOAfterSuccessAdapter:
        def __init__(self, sync_hook: Any) -> None:
            self.sync_hook = sync_hook

        async def after_success(
            self, hook_ctx: Any, response: httpx.Response
        ) -> httpx.Response | Exception:
            return await anyio.to_thread.run_sync(
                self.sync_hook.after_success, hook_ctx, response
            )

    class _AnyIOAfterErrorAdapter:
        def __init__(self, sync_hook: Any) -> None:
            self.sync_hook = sync_hook

        async def after_error(
            self,
            hook_ctx: Any,
            response: httpx.Response | None,
            error: Exception | None,
        ) -> tuple[httpx.Response | None, Exception | None] | Exception:
            return await anyio.to_thread.run_sync(
                self.sync_hook.after_error, hook_ctx, response, error
            )

    class _AnyIOAfterParseErrorAdapter:
        def __init__(self, sync_hook: Any) -> None:
            self.sync_hook = sync_hook

        async def after_parse_error(
            self, hook_ctx: Any, response: httpx.Response, error: Exception
        ) -> Exception:
            return await anyio.to_thread.run_sync(
                self.sync_hook.after_parse_error, hook_ctx, response, error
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
    if sdk_config is None:
        return
    try:
        async_hooks = sdk_config._async_hooks  # noqa: SLF001  # google-genai exposes no public accessor for its Interactions AsyncSDKHooks; needed to swap asyncio.to_thread adapters under Trio
    except AttributeError:
        return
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
        setattr(
            async_hooks,
            attr_name,
            [
                factory(hook._sync_hook)  # noqa: SLF001  # google-genai exposes no public accessor for the wrapped sync hook on SyncToAsync*Adapter; needed to run it via anyio.to_thread under Trio
                if (factory := adapters.get(type(hook))) is not None
                else hook
                for hook in hooks
            ],
        )


# ---------------------------------------------------------------------------
# Error Classification Helpers
# ---------------------------------------------------------------------------


def _break_exception_cycle(ex: BaseException) -> None:
    """Break `__cause__`/`__context__` cycles left by `_gaos.utils.retries`.

    `google.genai._gaos.utils.retries.retry_async` wraps non-retryable exceptions
    with `raise PermanentError(ex) from ex` and re-raises `e.inner`, setting
    `ex.__context__ = PermanentError` and hanging `rich.traceback` extraction.
    """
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
        cur = (
            cur.__cause__
            if cur.__cause__ is not None
            else (None if cur.__suppress_context__ else cur.__context__)
        )


def _retry_after_from_status_error(ex: BaseException) -> float | None:
    parsed = parse_retry_after_from_exception(ex)
    if parsed is not None:
        return parsed
    response = getattr(ex, "response", None)
    headers = getattr(response, "headers", None)
    return parse_retry_after(headers) if isinstance(headers, Mapping) else None


def is_interactions_auth_failure(ex: BaseException) -> bool:
    """Return True if `ex` (or its wrapped continuation cause) is HTTP 401."""
    root = _unwrap_continuation_error(ex).root
    if isinstance(root, GoogleInteractionsError):
        return root.status_code == 401 or (root.code or "").strip().lower() in (
            "authentication",
            "unauthenticated",
            "401",
        )
    if isinstance(root, AuthenticationError):
        return True
    if isinstance(root, APIStatusError):
        return getattr(root, "status_code", None) == 401
    return False


def should_retry_interactions_error(ex: BaseException) -> RetryDecision | None:
    """Classify retryability for Interactions API, continuation, and httpx errors."""
    unwrapped = _unwrap_continuation_error(ex)
    if unwrapped.is_continuation:
        if unwrapped.root is ex or isinstance(unwrapped.root, TimeoutError):
            return RetryDecision.transient()
        nested = should_retry_interactions_error(unwrapped.root)
        return nested if nested is not None else RetryDecision.no()

    if isinstance(ex, GoogleInteractionsError):
        if not ex.retryable:
            return RetryDecision.no()
        if ex.rate_limit:
            return RetryDecision.rate_limit(retry_after=ex.retry_after)
        return RetryDecision.transient(retry_after=ex.retry_after)

    if isinstance(ex, APIStatusError):
        status = getattr(ex, "status_code", None)
        if not isinstance(status, int) or not is_retryable_http_status(status):
            return RetryDecision.no()
        msg = str(getattr(ex, "message", "") or "")
        body = getattr(ex, "body", "") or ""
        if status == 429:
            if is_zero_quota_error(f"{msg} {body}"):
                return RetryDecision.no()
            return RetryDecision.rate_limit(
                retry_after=_retry_after_from_status_error(ex)
            )
        retry_after = _retry_after_from_status_error(ex)
        if status == 503 and "RESOURCE_EXHAUSTED" in f"{msg} {body}".upper():
            return RetryDecision.rate_limit(retry_after=retry_after)
        return RetryDecision.transient(retry_after=retry_after)

    if isinstance(ex, (APITimeoutError, APIConnectionError)):
        return RetryDecision.transient()

    if isinstance(ex, GeminiNextGenAPIClientError):
        return RetryDecision.no()

    if isinstance(ex, _HTTPX_RETRYABLE_ERRORS):
        return RetryDecision.transient()

    return None


def _output_has_content(output: ModelOutput) -> bool:
    if not output.choices:
        return False
    msg = output.choices[0].message
    if msg.tool_calls:
        return True
    if isinstance(msg.content, str):
        return bool(msg.content)
    return len(msg.content) > 0


def _blocked_or_overflow_model_output(
    code: str | None,
    message: str,
    model_name: str,
    *,
    usage: ModelUsage | None = None,
    input_context_tokens: int | None = None,
    delivered: bool = False,
) -> ModelOutput | None:
    """Convert a blocked or context-overflow error into a non-error `ModelOutput`."""
    output: ModelOutput | None = None
    if is_interactions_context_overflow(code, message):
        output = ModelOutput.from_content(
            model_name, content=message, stop_reason="model_length"
        )
    elif is_interactions_max_tokens_error(code):
        output = ModelOutput.from_content(
            model_name, content="", stop_reason="max_tokens"
        )
    elif is_interactions_blocked_error(code, message):
        norm_code = (code or "").strip().lower()
        category = (
            norm_code
            if norm_code
            and norm_code not in ("invalid_request", "invalid_argument", "400")
            else "safety"
        )
        output = ModelOutput(
            model=model_name,
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(
                        content="", model=model_name, source="generate"
                    ),
                    stop_reason="content_filter",
                    stop_details=StopDetails(
                        type=category,
                        explanation=message,
                        categories=[StopCategory(category=category)],
                    ),
                )
            ],
        )
    if output is not None:
        output.usage = usage
        output.input_context_tokens = input_context_tokens
        output._rejection = (
            output.stop_reason != "max_tokens"
            and not delivered
            and not usage_reported(usage)
        )
    return output


def _handle_interactions_bad_request(
    ex: BaseException,
    model_name: str,
    *,
    usage: ModelUsage | None = None,
    input_context_tokens: int | None = None,
    delivered: bool = False,
    response_id: str | None = None,
) -> ModelOutput | Exception:
    """Map HTTP 400 Interactions refusals and context overflows to `ModelOutput`."""
    body = getattr(ex, "body", None)
    parsed = extract_error_code_and_message(body, str(getattr(ex, "message", ex)))
    message = parsed.message or "Interactions API error"
    mapped = _blocked_or_overflow_model_output(
        parsed.code,
        message,
        model_name,
        usage=usage,
        input_context_tokens=input_context_tokens,
        delivered=delivered,
    )
    if mapped is not None:
        if response_id:
            mapped.response_id = response_id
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
    delivered: bool = False,
    normalized: bool = False,
) -> ModelOutput | None:
    """Inspect a terminal interaction with `status == 'failed'`."""
    serialized = (
        interaction
        if normalized and isinstance(interaction, dict)
        else serialize_interactions_obj(interaction)
    )
    if not isinstance(serialized, dict):
        return None
    if str(serialized.get("status") or "").strip().lower() != "failed":
        return None

    raw_errors = serialized.get("errors")
    entries = _collect_error_entries(serialized)
    err_usage: dict[str, Any] | None = None
    fallback_err_usage: dict[str, Any] | None = None
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if isinstance(err, Mapping):
                candidate = extract_error_usage(err)
                if candidate is not None:
                    if usage_reported(interactions_usage_to_model_usage(candidate)):
                        err_usage = candidate
                        break
                    if fallback_err_usage is None:
                        fallback_err_usage = candidate
    if err_usage is None:
        err_usage = fallback_err_usage

    if any(is_convertible_interactions_error(c, m) for c, m in entries):
        payload = serialized
        top_usage = serialized.get("usage")
        if err_usage is not None and not usage_reported(
            interactions_usage_to_model_usage(top_usage)
        ):
            payload = {**serialized, "usage": err_usage}
        output = interactions_model_output(
            payload,
            model_name,
            first_hop_input_tokens=first_hop_input_tokens,
            computer_use=computer_use,
            tools=tools,
            is_stored=False,
            is_continued=is_continued,
            _normalized=True,
        )
        raw_steps = serialized.get("steps")
        has_output_steps = isinstance(raw_steps, list) and any(
            is_output_step(s) for s in raw_steps
        )
        output._rejection = (
            output.stop_reason != "max_tokens"
            and not delivered
            and not has_output_steps
            and not _output_has_content(output)
            and not usage_reported(output.usage)
        )
        return output

    retryable = False
    rate_limit = False
    primary_code: str | None = None
    messages: list[str] = []
    for c, m in entries:
        if primary_code is None and c is not None:
            primary_code = c
        if m:
            messages.append(m)
        classification = classify_interactions_error_code(c, m)
        retryable = retryable or classification.retryable
        rate_limit = rate_limit or classification.rate_limit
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
# Streaming Execution & Background Polling
# ---------------------------------------------------------------------------


async def _generate_interactions_stream(
    interactions_resource: Any,
    create_kwargs: dict[str, Any],
    extra_headers: dict[str, str],
    *,
    accumulator: InteractionsStreamAccumulator,
    allow_non_terminal_eof: bool = False,
    timeout: float | None = None,
) -> StreamResult:
    """Execute a streaming Interactions call into caller-owned `accumulator`."""
    report_model_stream_start()
    call_kwargs: dict[str, Any] = {
        **create_kwargs,
        "extra_headers": extra_headers,
        "automatic_continuation": True,
    }
    if timeout is not None:
        call_kwargs["timeout"] = timeout

    async def _consume(event: Any) -> None:
        prev_completed = accumulator.completed_event_count
        await accumulator.process_event(event)
        if (
            current_receiving() is not None
            and accumulator.completed_event_count > prev_completed
            and accumulator.accumulated_usage is not None
        ):
            report_earlier_usage(
                interactions_usage_to_model_usage(accumulator.accumulated_usage),
                accumulator.first_hop_input_tokens,
            )

    stream = await interactions_resource.create(**call_kwargs)
    if hasattr(stream, "__aenter__"):
        async with stream as active_stream:
            async for event in active_stream:
                await _consume(event)
    else:
        async for event in stream:
            await _consume(event)

    terminal = accumulator.finalize_on_eof(allow_non_terminal=allow_non_terminal_eof)
    if terminal is None:
        raise GoogleInteractionsError(
            "Streaming Interactions response ended without a terminal interaction.completed event.",
            code="stream_incomplete",
            retryable=True,
            interaction_id=accumulator.latest_interaction_id,
        )

    is_continued = accumulator.hop_count > 1 or (
        accumulator.had_continuation
        and str(terminal.get("status") or "").strip().lower() == "failed"
    )
    first_hop_in = accumulator.first_hop_input_tokens if is_continued else None
    return StreamResult(
        interaction=terminal,
        first_hop_input_tokens=first_hop_in,
        is_continued=is_continued,
        delivered=accumulator.delivered,
    )


def _is_zero_quota_sdk_error(ex: BaseException) -> bool:
    msg = str(getattr(ex, "message", "") or "")
    body = getattr(ex, "body", "") or ""
    return is_zero_quota_error(f"{msg} {body}")


def _is_retryable_poll_error(ex: BaseException) -> bool:
    if isinstance(ex, _HTTPX_RETRYABLE_ERRORS):
        return True
    if isinstance(ex, RateLimitError):
        return not _is_zero_quota_sdk_error(ex)
    if isinstance(
        ex,
        (APIConnectionError, APITimeoutError, InternalServerError),
    ):
        return True
    if isinstance(ex, APIStatusError):
        status = getattr(ex, "status_code", None)
        if status == 429 and _is_zero_quota_sdk_error(ex):
            return False
        return isinstance(status, int) and is_retryable_http_status(status)
    return False


async def _cancel_interaction_best_effort(
    interactions_resource: Any,
    interaction_id: str,
    poll_headers: dict[str, str] | None,
) -> None:
    """Best-effort shielded cancel when caller cancels or our timeout expires."""
    with anyio.move_on_after(5, shield=True):
        try:
            kwargs: dict[str, Any] = {}
            if poll_headers:
                kwargs["extra_headers"] = poll_headers
            await interactions_resource.cancel(interaction_id, **kwargs)
        except Exception as cancel_ex:
            logger.debug(
                f"Best-effort cancel for background interaction {interaction_id} failed: {cancel_ex}"
            )


async def _sleep_with_heartbeat(
    delay: float, *, report_progress: bool, heartbeat_interval: float | None
) -> None:
    if (
        not report_progress
        or heartbeat_interval is None
        or heartbeat_interval <= 0
        or delay <= heartbeat_interval
    ):
        await anyio.sleep(delay)
        return
    remaining = delay
    while remaining > 0:
        step = min(remaining, heartbeat_interval)
        await anyio.sleep(step)
        remaining -= step
        if remaining > 0:
            report_model_stream_progress()


async def _wait_for_background_interaction(
    interactions_resource: Any,
    interaction: Any,
    model_name: str,
    *,
    poll_headers: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
    refresh_oauth: Callable[[], Awaitable[None]] | None = None,
    report_progress: bool = False,
    heartbeat_interval: float | None = None,
) -> Any:
    """Poll `interactions.get(id)` until terminal status.

    Cancels the remote interaction only on caller cancellation or deadline
    expiry; transient poll failures propagate without destroying the job.
    """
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

    if timeout_seconds is not None and timeout_seconds <= 0:
        await _cancel_interaction_best_effort(
            interactions_resource, interaction_id, poll_headers
        )
        raise _BackgroundPollTimeoutError(
            f"Background interaction {interaction_id} exceeded timeout before polling.",
            interaction_id=interaction_id,
        )

    async def _get_once(target_id: str) -> Any:
        with polling():
            if poll_headers:
                return await interactions_resource.get(
                    target_id, extra_headers=poll_headers
                )
            return await interactions_resource.get(target_id)

    log_before_sleep = log_httpx_retry_attempt(f"background polling: {model_name}")

    def _before_poll_sleep(retry_state: Any) -> None:
        if report_progress:
            report_model_stream_progress()
        log_before_sleep(retry_state)

    @retry(
        wait=wait_exponential_jitter(initial=1, max=30),
        stop=stop_after_attempt(6) | stop_after_delay(120),
        retry=retry_if_exception(_is_retryable_poll_error),
        reraise=True,
        before_sleep=_before_poll_sleep,
    )
    async def poll_once(target_id: str) -> Any:
        try:
            return await _get_once(target_id)
        except Exception as ex:
            if refresh_oauth is not None and is_interactions_auth_failure(ex):
                await refresh_oauth()
                return await _get_once(target_id)
            raise

    async def _poll_loop() -> Any:
        nonlocal status
        poll_index = 0
        current = interaction
        while status in _NON_TERMINAL_STATUSES:
            delay = _POLL_SCHEDULE_SECONDS[
                min(poll_index, len(_POLL_SCHEDULE_SECONDS) - 1)
            ]
            poll_index += 1
            await _sleep_with_heartbeat(
                delay,
                report_progress=report_progress,
                heartbeat_interval=heartbeat_interval,
            )
            current = await poll_once(interaction_id)
            if report_progress:
                report_model_stream_progress()
            cur_ser = serialize_interactions_obj(current)
            status = (
                str(cur_ser.get("status") or "").strip().lower()
                if isinstance(cur_ser, dict)
                else ""
            )
        return current

    try:
        if timeout_seconds is not None:
            result: Any = interaction
            with anyio.move_on_after(timeout_seconds) as scope:
                result = await _poll_loop()
            if scope.cancelled_caught:
                await _cancel_interaction_best_effort(
                    interactions_resource, interaction_id, poll_headers
                )
                raise _BackgroundPollTimeoutError(
                    f"Background interaction {interaction_id} timed out during polling.",
                    interaction_id=interaction_id,
                )
            return result
        return await _poll_loop()
    except anyio.get_cancelled_exc_class():
        await _cancel_interaction_best_effort(
            interactions_resource, interaction_id, poll_headers
        )
        raise


# ---------------------------------------------------------------------------
# Extra-Body Merging & Partial Error Billing Helpers
# ---------------------------------------------------------------------------


def _merge_extra_generation_config(
    base_gen_cfg: dict[str, Any], extra_gen_cfg: Any
) -> dict[str, Any]:
    if extra_gen_cfg is None:
        return base_gen_cfg
    if not isinstance(extra_gen_cfg, Mapping):
        raise ValueError(
            "extra_body.generation_config must be a mapping, "
            f"got {type(extra_gen_cfg).__name__}."
        )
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


def _split_extra_body(extra_body: Mapping[str, Any]) -> _ExtraBodySplit:
    ignored = sorted(
        k
        for k in extra_body
        if normalize_google_key(k) in _NORMALIZED_INSPECT_OWNED_EXTRA_BODY_KEYS
    )
    if ignored:
        warn_once(
            logger,
            f"extra_body fields {ignored} are set by Inspect and are not sent as given.",
        )

    direct: dict[str, Any] = {}
    passthrough: dict[str, Any] = {}
    for k, v in extra_body.items():
        if normalize_google_key(k) in _NORMALIZED_INSPECT_OWNED_EXTRA_BODY_KEYS:
            continue
        if k in _DIRECT_CREATE_EXTRA_BODY_KEYS:
            if v is not None:
                direct[k] = v
        elif k not in _CONSUMED_EXTRA_BODY_KEYS:
            passthrough[k] = v
    return _ExtraBodySplit(direct=direct, passthrough=passthrough)


async def _extract_json_response_usage(response: Any) -> dict[str, Any] | None:
    """Read `usage` from a 2xx JSON httpx response without consuming it for callers.

    `httpx.Response.aread()` caches the body so the SDK's subsequent
    `aiter_text()` yields the same bytes.
    """
    resp_headers = getattr(response, "headers", None)
    content_type = (
        str(resp_headers.get("content-type", "")).lower()
        if isinstance(resp_headers, Mapping)
        else ""
    )
    if "text/event-stream" in content_type or (
        content_type and "json" not in content_type
    ):
        return None
    aread = getattr(response, "aread", None)
    if not callable(aread):
        return None
    raw = await aread()
    if not isinstance(raw, (bytes, bytearray, str)):
        return None
    with suppress(ValueError, UnicodeDecodeError):
        payload = json.loads(raw)
        if isinstance(payload, dict):
            usage = payload.get("usage")
            if isinstance(usage, dict):
                return usage
    return None


class _ErrorBillingContext(NamedTuple):
    usage: ModelUsage | None
    input_context_tokens: int | None
    delivered: bool


def _collect_error_billing(
    root_body: Any,
    *,
    partial_interaction: dict[str, Any] | None,
    accumulator: InteractionsStreamAccumulator | None,
    is_continuation: bool = False,
) -> _ErrorBillingContext:
    """Gather billed usage, input context tokens, and delivery state for error mapping."""
    err_usage = extract_error_usage(root_body)
    if accumulator is not None:
        is_next_hop_ckpt = (
            is_continuation
            and accumulator.checkpoint_token is not None
            and not accumulator.has_content_since_checkpoint
        )
        usage_dict = accumulator.latest_usage_snapshot(
            extra_usage=err_usage, extra_is_next_hop=is_next_hop_ckpt
        )
        usage = interactions_usage_to_model_usage(usage_dict)
        if accumulator.hop_count >= 1:
            input_ctx = accumulator.first_hop_input_tokens
        elif is_next_hop_ckpt:
            ckpt_in_flight = (
                accumulator.latest_hop_usage or accumulator.checkpoint_usage
            )
            input_ctx = (
                interactions_usage_input_context_tokens(ckpt_in_flight)
                if ckpt_in_flight is not None
                and usage_reported(interactions_usage_to_model_usage(ckpt_in_flight))
                else None
            )
        else:
            input_ctx = interactions_usage_input_context_tokens(usage_dict)
        delivered = accumulator.delivered or usage_reported(usage)
        return _ErrorBillingContext(usage, input_ctx, delivered)

    if partial_interaction is not None:
        raw_partial_usage = partial_interaction.get("usage")
        partial_usage = (
            raw_partial_usage
            if isinstance(raw_partial_usage, dict)
            and usage_reported(interactions_usage_to_model_usage(raw_partial_usage))
            else None
        )
        cont_ids = partial_interaction.get("continuation_ids")
        is_multi_hop = isinstance(cont_ids, list) and len(cont_ids) > 1
        has_init = (
            partial_usage is not None
            and partial_usage.get("initial_input_tokens") is not None
        )
        first_hop_known = partial_usage is not None and (not is_multi_hop or has_init)
        merged = merge_usage_dicts(
            partial_usage,
            err_usage,
            first_hop_measured=first_hop_known,
        )
        usage = interactions_usage_to_model_usage(merged)
        raw_steps = partial_interaction.get("steps")
        has_steps = isinstance(raw_steps, list) and any(
            is_output_step(s) for s in raw_steps
        )
        input_ctx = (
            interactions_usage_input_context_tokens(
                partial_usage, require_initial=is_multi_hop
            )
            if first_hop_known
            else None
        )
        return _ErrorBillingContext(
            usage, input_ctx, has_steps or usage_reported(usage)
        )

    if err_usage is not None:
        usage = interactions_usage_to_model_usage(err_usage)
        return _ErrorBillingContext(
            usage,
            interactions_usage_input_context_tokens(err_usage),
            usage_reported(usage),
        )
    return _ErrorBillingContext(None, None, False)


def _collect_secret_replacements(value: Any, out: dict[str, str]) -> None:
    if isinstance(value, Mapping):
        if value.get("type") == "mcp_server":
            headers = value.get("headers")
            if isinstance(headers, Mapping):
                for hv in headers.values():
                    if isinstance(hv, str) and hv and hv != REDACTED:
                        out[hv] = REDACTED
            url = value.get("url")
            if isinstance(url, str) and (redacted_url := redact_url(url)) != url:
                out[url] = redacted_url
        webhook = value.get("webhook_config")
        if isinstance(webhook, Mapping):
            uris = webhook.get("uris")
            if isinstance(uris, (list, tuple)):
                for uri in uris:
                    if (
                        isinstance(uri, str)
                        and (redacted_uri := redact_url(uri)) != uri
                    ):
                        out[uri] = redacted_uri
        for item in value.values():
            _collect_secret_replacements(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_secret_replacements(item, out)


def _scrub_secrets(text: str, replacements: Sequence[tuple[str, str]]) -> str:
    result = text
    for raw, replacement in replacements:
        result = result.replace(raw, replacement)
    return result


def _sanitize_exception_secrets(
    ex: BaseException, replacements: Sequence[tuple[str, str]]
) -> None:
    if ex.args:
        ex.args = tuple(
            _scrub_secrets(a, replacements) if isinstance(a, str) else a
            for a in ex.args
        )
    raw_msg = getattr(ex, "message", None)
    if isinstance(raw_msg, str):
        with suppress(AttributeError, TypeError):
            object.__setattr__(ex, "message", _scrub_secrets(raw_msg, replacements))
    raw_body = getattr(ex, "body", None)
    if isinstance(raw_body, dict):
        with suppress(AttributeError, TypeError):
            object.__setattr__(ex, "body", redact_interactions_mcp_tools(raw_body))
    elif isinstance(raw_body, str):
        with suppress(AttributeError, TypeError):
            object.__setattr__(ex, "body", _scrub_secrets(raw_body, replacements))


def _record_redacted_error(
    model_call: ModelCall,
    payload: Any,
    elapsed: float,
    *exceptions: BaseException,
) -> None:
    err_dict = as_error_response(payload)
    replacements: dict[str, str] = {}
    _collect_secret_replacements(err_dict, replacements)
    redacted_err = redact_interactions_mcp_tools(err_dict)
    model_call.set_error(redacted_err, elapsed)
    if not replacements and redacted_err is err_dict:
        return
    ordered = sorted(replacements.items(), key=lambda pair: len(pair[0]), reverse=True)
    seen: set[int] = set()
    pending: list[BaseException] = list(exceptions)
    while pending:
        err = pending.pop()
        if id(err) in seen:
            continue
        seen.add(id(err))
        _sanitize_exception_secrets(err, ordered)
        if err.__cause__ is not None:
            pending.append(err.__cause__)
        if err.__context__ is not None:
            pending.append(err.__context__)


def _error_payload_for_model_call(ex: BaseException, default_code: int) -> Any:
    body = getattr(ex, "body", None)
    if body is not None:
        return body
    return {
        "error": {
            "message": str(getattr(ex, "message", ex) or ""),
            "code": getattr(ex, "status_code", default_code),
        }
    }


def _resolve_model_safety_settings(
    extra_body: Mapping[str, Any],
    *,
    is_agent: bool,
    explicit_safety_settings: Sequence[
        SafetySettingDict | SafetySetting | Mapping[str, Any]
    ]
    | Mapping[str, str],
) -> list[dict[str, Any]]:
    if "safety_settings" in extra_body and extra_body["safety_settings"] is not None:
        raw_extra = extra_body["safety_settings"]
        if isinstance(raw_extra, (Sequence, Mapping)) and not isinstance(
            raw_extra, str
        ):
            return interactions_safety_settings(raw_extra)
        raise ValueError(
            "extra_body.safety_settings must be a list or dict, "
            f"got {type(raw_extra).__name__}."
        )
    if is_agent:
        return (
            interactions_safety_settings(explicit_safety_settings)
            if explicit_safety_settings
            else []
        )
    if explicit_safety_settings:
        explicit_wire = interactions_safety_settings(explicit_safety_settings)
        return interactions_safety_settings(
            [*DEFAULT_INTERACTIONS_SAFETY_SETTINGS, *explicit_wire]
        )
    return [dict(s) for s in DEFAULT_INTERACTIONS_SAFETY_SETTINGS]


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
    explicit_safety_settings: Sequence[
        SafetySettingDict | SafetySetting | Mapping[str, Any]
    ]
    | Mapping[str, str] = (),
    interactions_store: bool | None,
    background: bool | None,
    service_tier: str | None,
    streaming: bool | None,
    refresh_oauth: Callable[[], Awaitable[None]] | None = None,
    chain_scope: str | None = None,
    async_httpx_client: Any = None,
) -> tuple[ModelOutput | Exception, ModelCall]:
    """Generate a `ModelOutput` using Google's Gemini Interactions API."""
    extra_body: dict[str, Any] = (
        dict(config.extra_body) if isinstance(config.extra_body, Mapping) else {}
    )

    agent_name: str | None = None
    if "agent" in extra_body and extra_body["agent"] is not None:
        raw_agent = extra_body["agent"]
        if not isinstance(raw_agent, str) or not raw_agent.strip():
            detail = (
                "empty string"
                if isinstance(raw_agent, str)
                else type(raw_agent).__name__
            )
            raise ValueError(
                f"extra_body.agent must be a non-empty string, got {detail}."
            )
        agent_name = raw_agent.strip()
    is_agent = agent_name is not None
    if not is_agent and extra_body.get("agent_config") is not None:
        raise ValueError("extra_body.agent_config requires extra_body.agent to be set.")

    effective_store_arg = interactions_store
    if "store" in extra_body and extra_body["store"] is not None:
        raw_store = extra_body["store"]
        if not isinstance(raw_store, bool):
            raise ValueError(
                f"extra_body.store must be a boolean, got {type(raw_store).__name__}."
            )
        if effective_store_arg is None:
            effective_store_arg = raw_store
        elif raw_store != effective_store_arg:
            warn_once(
                logger,
                f"Both model arg interactions_store={effective_store_arg} and "
                f"extra_body.store={raw_store} were set; interactions_store takes precedence.",
            )

    effective_background_arg = background
    if "background" in extra_body and extra_body["background"] is not None:
        raw_bg = extra_body["background"]
        if not isinstance(raw_bg, bool):
            raise ValueError(
                f"extra_body.background must be a boolean, got {type(raw_bg).__name__}."
            )
        if effective_background_arg is None:
            effective_background_arg = raw_bg
        elif raw_bg != effective_background_arg:
            warn_once(
                logger,
                f"Both model arg background={effective_background_arg} and "
                f"extra_body.background={raw_bg} were set; background takes precedence.",
            )

    if effective_background_arg is True and effective_store_arg is False:
        raise ValueError(
            "Interactions API background=True requires store=True "
            "(cannot combine background=True with interactions_store=False)."
        )

    effective_service_tier = normalize_service_tier(service_tier)
    if "service_tier" in extra_body and extra_body["service_tier"] is not None:
        extra_tier = normalize_service_tier(extra_body["service_tier"])
        if effective_service_tier is None:
            effective_service_tier = extra_tier
        elif extra_tier != effective_service_tier:
            warn_once(
                logger,
                f"Both model arg service_tier={effective_service_tier!r} and "
                f"extra_body.service_tier={extra_tier!r} were set; model arg takes precedence.",
            )

    explicit_prev_id: str | None = None
    if "previous_interaction_id" in extra_body:
        raw_prev = extra_body["previous_interaction_id"]
        if isinstance(raw_prev, str) and raw_prev:
            explicit_prev_id = raw_prev
        elif raw_prev is not None and raw_prev != "":
            raise ValueError(
                "extra_body.previous_interaction_id must be a string, "
                f"got {type(raw_prev).__name__}."
            )

    if effective_store_arg is False and explicit_prev_id is not None:
        raise ValueError(
            "Interactions API cannot combine store=False with previous_interaction_id."
        )

    target_name = agent_name or model_name
    chain_scope = (
        chain_scope
        if chain_scope is not None
        else build_chain_scope(
            target_name, vertex=bool(getattr(client, "vertexai", False))
        )
    )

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
    if (
        tool_choice == "none"
        and wire_tools
        and not any(t.get("type") == "function" for t in wire_tools)
    ):
        wire_tools = []
    has_computer_use = any(t.get("type") == "computer_use" for t in wire_tools)

    cfg_params = interactions_generation_config(
        config, tools, tool_choice, model_info, wire_tools=wire_tools
    )
    gen_config = _merge_extra_generation_config(
        cfg_params.generation_config, extra_body.get("generation_config")
    )
    if is_agent and gen_config:
        explicit_agent_gen = sorted(k for k in gen_config if k != "thinking_summaries")
        if explicit_agent_gen:
            warn_once(
                logger,
                f"Interactions API agent requests do not accept generation_config "
                f"fields {explicit_agent_gen}; omitting generation_config.",
            )
        gen_config = {}

    wire_safety = _resolve_model_safety_settings(
        extra_body,
        is_agent=is_agent,
        explicit_safety_settings=explicit_safety_settings,
    )

    if streaming is True:
        use_stream = True
    elif (
        streaming is False
        or resolved_store.background
        or is_agent
        or effective_service_tier == "deferred"
    ):
        use_stream = False
    else:
        from inspect_ai.model._stream import model_stream_requested

        use_stream = model_stream_requested()

    extra_split = _split_extra_body(extra_body)

    request_body: dict[str, Any] = {"input": input_steps.steps}
    request_body["agent" if is_agent else "model"] = target_name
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
    for k, v in extra_split.direct.items():
        if k != "agent":
            request_body[k] = v

    interactions_resource = client.aio.interactions
    _ensure_trio_interactions_hooks(interactions_resource)

    create_timeout: float | None = (
        float(config.timeout) if config.timeout is not None else None
    )
    call_deadline: float | None = (
        anyio.current_time() + create_timeout if create_timeout is not None else None
    )

    with http_hooks.request() as request_id:
        user_headers = dict(config.extra_headers) if config.extra_headers else {}
        filtered_user_headers = {
            k: v
            for k, v in user_headers.items()
            if k.lower() != HttpHooks.REQUEST_ID_HEADER
        }
        extra_headers = {
            HttpHooks.REQUEST_ID_HEADER: request_id,
            **filtered_user_headers,
        }
        poll_headers = {
            k: v
            for k, v in filtered_user_headers.items()
            if k.lower() not in INSPECT_HEADERS
        } or None
        accumulated_time = 0.0
        seen_2xx_post = False
        seen_redirect_post = False
        sent_post = False
        answered_post = False
        completed_events_at_send = 0
        unary_hop_count = 0
        unary_first_hop_measured = False
        unary_first_hop_input_tokens: int | None = None
        unary_usage: dict[str, Any] | None = None
        stream_accumulator: InteractionsStreamAccumulator | None = None

        def _finish_request_time() -> float:
            return accumulated_time + http_hooks.end_request(request_id)

        # Shared httpx hooks separate multi-hop continuation POSTs (both unary
        # and streaming, including mid-hop checkpoint resumes) without counting
        # them as HTTP retries or dropping Hop 1 SSE body read duration. Under
        # an active sentinel sidecar they also run before HttpxHooks.request_hook
        # so each earlier leg is judged and its usage reported before the next
        # continuation POST is signed, recorded, or sent.
        req_hook_list: list[Any] | None = None
        resp_hook_list: list[Any] | None = None
        event_hooks = getattr(async_httpx_client, "event_hooks", None)

        def _report_billing(billing: _ErrorBillingContext | None) -> None:
            if billing is not None and (
                billing.usage is not None or billing.input_context_tokens is not None
            ):
                report_earlier_usage(billing.usage, billing.input_context_tokens)

        async def _before_leg_hook(request: Any) -> None:
            nonlocal accumulated_time, seen_2xx_post, seen_redirect_post
            nonlocal sent_post, completed_events_at_send
            headers = getattr(request, "headers", None)
            if not (
                getattr(request, "method", None) == "POST"
                and isinstance(headers, Mapping)
                and headers.get(HttpHooks.REQUEST_ID_HEADER) == request_id
            ):
                return
            prev_was_2xx = seen_2xx_post
            prev_was_redirect = seen_redirect_post
            seen_redirect_post = False
            if prev_was_2xx:
                seen_2xx_post = False
                accumulated_time += http_hooks.restart_request(request_id)
            received = current_receiving()
            if received is not None:
                if (
                    sent_post
                    and not prev_was_redirect
                    and (prev_was_2xx or (use_stream and answered_post))
                ):
                    failed: GoogleInteractionsError | None = None
                    pending_stream_billing: _ErrorBillingContext | None = None
                    if stream_accumulator is not None:
                        prev_completed = (
                            prev_was_2xx
                            and stream_accumulator.completed_event_count
                            > completed_events_at_send
                        )
                        stream_billing = _collect_error_billing(
                            None,
                            partial_interaction=None,
                            accumulator=stream_accumulator,
                            is_continuation=True,
                        )
                        if prev_completed:
                            _report_billing(stream_billing)
                        else:
                            # Keep only committed prior hops before asking so a
                            # mid-stream refusal with judgment.usage for the
                            # dropped hop is not double-counted.
                            if stream_accumulator.accumulated_usage is not None:
                                report_earlier_usage(
                                    interactions_usage_to_model_usage(
                                        stream_accumulator.accumulated_usage
                                    ),
                                    stream_accumulator.first_hop_input_tokens,
                                )
                            pending_stream_billing = stream_billing
                            # Non-APIConnectionError so the SDK's stream loop
                            # stops immediately instead of reconnecting.
                            failed = GoogleInteractionsError(
                                "Streaming Interactions request ended before "
                                "completion and the sentinel sidecar did not "
                                "allow resuming it.",
                                code="stream_interrupted",
                                retryable=False,
                                interaction_id=stream_accumulator.latest_interaction_id,
                            )
                    try:
                        await judged_before_next_request(continues=True, failed=failed)
                    except Exception as exc:
                        if failed is not None and exc is failed:
                            # judged_before_next_request clears received.looked;
                            # fetch it once here (reused by refused_output) so
                            # busy/auto-unavailable drops stay retryable while
                            # refusals and hard unjudged errors fail right away.
                            try:
                                with asking_between_requests(received):
                                    looked = await request_result(
                                        received, replied=False
                                    )
                            except Exception as lookup_ex:
                                received.stop(lookup_ex)
                                raise
                            if (
                                looked.state == "not_judged" and looked.reason == "busy"
                            ) or (
                                looked.state == "unavailable"
                                and received.mode != "required"
                            ):
                                failed.retryable = True
                            raise
                        _report_billing(pending_stream_billing)
                        raise
                    _report_billing(pending_stream_billing)
                report_continued(answered_post)
            sent_post = True
            if stream_accumulator is not None:
                completed_events_at_send = stream_accumulator.completed_event_count

        async def _after_leg_hook(response: Any) -> None:
            nonlocal seen_2xx_post, seen_redirect_post, answered_post, unary_hop_count
            nonlocal unary_first_hop_measured, unary_first_hop_input_tokens, unary_usage
            req = getattr(response, "request", None)
            headers = getattr(req, "headers", None)
            status_code = getattr(response, "status_code", 0)
            if not (
                getattr(req, "method", None) == "POST"
                and isinstance(headers, Mapping)
                and headers.get(HttpHooks.REQUEST_ID_HEADER) == request_id
                and isinstance(status_code, int)
            ):
                return
            if not (200 <= status_code < 300):
                seen_redirect_post = bool(
                    getattr(response, "has_redirect_location", False)
                )
                return
            seen_redirect_post = False
            seen_2xx_post = True
            answered_post = True
            if current_receiving() is not None and not use_stream:
                raw_usage = await _extract_json_response_usage(response)
                unary_hop_count += 1
                has_usage = raw_usage is not None and usage_reported(
                    interactions_usage_to_model_usage(raw_usage)
                )
                if unary_hop_count == 1 and has_usage and raw_usage is not None:
                    unary_first_hop_measured = True
                    unary_first_hop_input_tokens = (
                        interactions_usage_input_context_tokens(raw_usage)
                    )
                if has_usage and raw_usage is not None:
                    unary_usage = merge_usage_dicts(
                        unary_usage,
                        raw_usage,
                        first_hop_measured=unary_first_hop_measured,
                    )
                    report_earlier_usage(
                        interactions_usage_to_model_usage(unary_usage),
                        unary_first_hop_input_tokens,
                    )

        if (
            isinstance(event_hooks, Mapping)
            and isinstance(event_hooks.get("request"), list)
            and isinstance(event_hooks.get("response"), list)
        ):
            req_hook_list = event_hooks["request"]
            resp_hook_list = event_hooks["response"]
            req_hook_list.insert(0, _before_leg_hook)
            resp_hook_list.append(_after_leg_hook)

        logged_request = redact_interactions_mcp_tools(
            dict(request_body) | extra_split.passthrough
        )
        model_call = set_active_model_event_call(
            request=logged_request,
            filter=interactions_model_call_filter,
        )

        create_kwargs = dict(request_body)
        if extra_split.passthrough:
            create_kwargs["extra_body"] = extra_split.passthrough

        first_hop_input_tokens: int | None = None
        stream_continued = False
        stream_delivered = False

        def _remaining_timeout() -> float | None:
            if call_deadline is None:
                return None
            return max(call_deadline - anyio.current_time(), 0.0)

        in_background_poll = False
        try:
            if use_stream:
                stream_accumulator = InteractionsStreamAccumulator(
                    auto_continuation_enabled=not (
                        resolved_store.background or is_agent
                    ),
                )
                stream_res = await _generate_interactions_stream(
                    interactions_resource,
                    create_kwargs,
                    extra_headers=extra_headers,
                    accumulator=stream_accumulator,
                    allow_non_terminal_eof=resolved_store.background or is_agent,
                    timeout=create_timeout,
                )
                raw_response: Any = stream_res.interaction
                first_hop_input_tokens = stream_res.first_hop_input_tokens
                stream_continued = stream_res.is_continued
                stream_delivered = stream_res.delivered
                if resolved_store.background or is_agent:
                    in_background_poll = True
                    heartbeat = (
                        config.stream_idle_timeout / 2.0
                        if config.stream_idle_timeout is not None
                        and config.stream_idle_timeout > 0
                        else None
                    )
                    polled = await _wait_for_background_interaction(
                        interactions_resource,
                        raw_response,
                        target_name,
                        poll_headers=poll_headers,
                        timeout_seconds=_remaining_timeout(),
                        refresh_oauth=refresh_oauth,
                        report_progress=True,
                        heartbeat_interval=heartbeat,
                    )
                    if polled is not raw_response:
                        polled_ser = serialize_interactions_obj(polled)
                        if (
                            isinstance(polled_ser, dict)
                            and stream_accumulator.committed_hops
                        ):
                            merged_poll = stream_accumulator.merge_polled_interaction(
                                polled_ser
                            )
                            polled_ser = merged_poll.interaction
                            first_hop_input_tokens = merged_poll.first_hop_input_tokens
                            stream_continued = merged_poll.is_continued
                        raw_response = polled_ser
            elif resolved_store.background or is_agent:
                bg_kwargs: dict[str, Any] = {
                    **create_kwargs,
                    "extra_headers": extra_headers,
                }
                if create_timeout is not None:
                    bg_kwargs["timeout"] = create_timeout
                raw_response = await interactions_resource.create(**bg_kwargs)
                in_background_poll = True
                raw_response = await _wait_for_background_interaction(
                    interactions_resource,
                    raw_response,
                    target_name,
                    poll_headers=poll_headers,
                    timeout_seconds=_remaining_timeout(),
                    refresh_oauth=refresh_oauth,
                )
            else:
                unary_kwargs: dict[str, Any] = {
                    **create_kwargs,
                    "extra_headers": extra_headers,
                    "automatic_continuation": True,
                }
                if create_timeout is not None:
                    unary_kwargs["timeout"] = create_timeout
                raw_response = await interactions_resource.create(**unary_kwargs)
        except anyio.get_cancelled_exc_class():
            if (
                (resolved_store.background or is_agent)
                and not in_background_poll
                and stream_accumulator is not None
                and stream_accumulator.terminal_interaction is None
                and stream_accumulator.latest_interaction_id
            ):
                await _cancel_interaction_best_effort(
                    interactions_resource,
                    stream_accumulator.latest_interaction_id,
                    poll_headers,
                )
            raise
        except Exception as ex:
            _break_exception_cycle(ex)
            unwrapped = _unwrap_continuation_error(ex)
            if unwrapped.root is not ex:
                _break_exception_cycle(unwrapped.root)
            root = unwrapped.root
            elapsed = _finish_request_time()

            if isinstance(root, BadRequestError):
                _record_redacted_error(
                    model_call,
                    _error_payload_for_model_call(root, 400),
                    elapsed,
                    root,
                    ex,
                )
                partial = unwrapped.partial_interaction
                billing = _collect_error_billing(
                    getattr(root, "body", None),
                    partial_interaction=partial,
                    accumulator=stream_accumulator,
                    is_continuation=unwrapped.is_continuation,
                )
                partial_model = (
                    partial.get("model")
                    if isinstance(partial, dict)
                    and isinstance(partial.get("model"), str)
                    and partial.get("model")
                    else None
                )
                served_model = (
                    (stream_accumulator.latest_model if stream_accumulator else None)
                    or partial_model
                    or target_name
                )
                partial_id = (
                    partial.get("id")
                    if isinstance(partial, dict)
                    and isinstance(partial.get("id"), str)
                    and partial.get("id")
                    else None
                )
                err_response_id = (
                    stream_accumulator.latest_interaction_id
                    if stream_accumulator
                    else None
                ) or partial_id
                return (
                    _handle_interactions_bad_request(
                        root,
                        served_model,
                        usage=billing.usage,
                        input_context_tokens=billing.input_context_tokens,
                        delivered=billing.delivered,
                        response_id=err_response_id,
                    ),
                    model_call,
                )

            if isinstance(root, RateLimitError):
                raw_msg = str(getattr(root, "message", root) or "")
                zero_quota = is_zero_quota_error(
                    f"{raw_msg} {getattr(root, 'body', '') or ''}"
                )
                _record_redacted_error(
                    model_call,
                    _error_payload_for_model_call(root, 429),
                    elapsed,
                    root,
                    ex,
                )
                if zero_quota:
                    sanitized_msg = str(getattr(root, "message", root) or "")
                    return RuntimeError(sanitized_msg), model_call
                raise

            if (
                isinstance(root, (APIStatusError, APIResponseValidationError))
                and getattr(root, "body", None) is not None
            ):
                err_payload: Any = getattr(root, "body")
            elif isinstance(root, GoogleInteractionsError) and root.body is not None:
                err_payload = root.body
            else:
                err_payload = {"error": {"type": type(ex).__name__, "message": str(ex)}}
            _record_redacted_error(model_call, err_payload, elapsed, root, ex)
            if (
                isinstance(root, NotFoundError)
                and resolved_store.previous_interaction_id is not None
                and not in_background_poll
                and not unwrapped.is_continuation
            ):
                ex.add_note(
                    f"previous_interaction_id={resolved_store.previous_interaction_id!r} "
                    "may have expired, been deleted, or belong to a different "
                    "project, location, or backend (other missing resources can "
                    "also return 404)."
                )
            raise
        finally:
            if req_hook_list is not None and _before_leg_hook in req_hook_list:
                req_hook_list.remove(_before_leg_hook)
            if resp_hook_list is not None and _after_leg_hook in resp_hook_list:
                resp_hook_list.remove(_after_leg_hook)

        serialized_response = serialize_interactions_obj(raw_response)

        try:
            failed_output = _check_failed_interaction(
                serialized_response,
                target_name,
                first_hop_input_tokens=first_hop_input_tokens,
                computer_use=has_computer_use,
                tools=tools,
                is_continued=stream_continued,
                delivered=stream_delivered,
                normalized=True,
            )
        except GoogleInteractionsError as ex:
            _record_redacted_error(
                model_call,
                ex.body if ex.body is not None else {"error": {"message": str(ex)}},
                _finish_request_time(),
                ex,
            )
            raise

        model_call.set_response(
            redact_interactions_mcp_tools(serialized_response)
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
            _normalized=True,
        )
        return output, model_call
