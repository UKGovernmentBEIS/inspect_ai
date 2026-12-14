from __future__ import annotations

import functools
import inspect
from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from tenacity import RetryCallState

_http_retries_count: int = 0


def report_http_retry(
    kind: Literal["rate_limit", "transient"] = "transient",
    retry_after: float | None = None,
    model: str | None = None,
    sample: bool = True,
) -> None:
    """Report an HTTP retry event.

    `kind="rate_limit"` (HTTP 429 or provider-specific equivalents) signals
    the adaptive controller to scale down. `kind="transient"` (default —
    5xx, timeouts, network errors) only marks the request as retried,
    pausing scale-up but not triggering a cut.

    `model` is the qualified `provider/model` name (NOT the bare provider
    model name — see the key discipline in `design/model-throughput.md`);
    when set, the retry is additionally attributed to that model in the
    per-model throughput registry. Call sites without model context (e.g.
    non-model traffic) leave it None and count only toward the global scalar.

    `sample=False` leaves the retry off the active sample and its model event,
    for a retry made on behalf of several samples (a batcher's admin operations).
    """
    from inspect_ai.log._samples import report_active_sample_retry
    from inspect_ai.util._concurrency import _active_controller, _request_had_retry

    # bump global counter
    global _http_retries_count
    _http_retries_count = _http_retries_count + 1

    # attribute to the model's throughput registry when the caller knows it
    if model is not None:
        from inspect_ai.model._throughput import record_retry

        record_retry(model, kind)

    # report sample retry
    if sample:
        report_active_sample_retry()

    # mark request as retried so the eventual success won't count as scale-up
    _request_had_retry.set(True)

    # only rate-limit retries scale the controller down
    if kind == "rate_limit":
        controller = _active_controller.get()
        if controller is not None:
            controller.notify_retry(retry_after=retry_after)


def http_retries_count() -> int:
    return _http_retries_count


def sample_context_prefix() -> str:
    """Build a compact prefix like "[Abc12xY mmlu/42/1 openai/gpt-4o] " from the active sample, or ""."""
    from inspect_ai.log._samples import sample_active

    active = sample_active()
    if active is None:
        return ""
    return (
        f"[{active.id} {active.task}/{active.sample.id}/{active.epoch} {active.model}] "
    )


class RetryErrorInfo(NamedTuple):
    exception_type: str | None
    status_code: int | None


def _retry_exception(retry_state: RetryCallState) -> BaseException | None:
    """Exception that triggered the retry, unwrapping a tenacity RetryError.

    chatapi retries httpx errors *below* the outer retry loop, so the outer loop
    sees a `RetryError` whose real cause (e.g. `httpx.HTTPStatusError`) lives in
    `__cause__` (see chatapi.classify_chat_api_error). Report that cause — the
    bare "RetryError" type name tells a hook nothing.
    """
    if retry_state.outcome is None:
        return None
    ex = retry_state.outcome.exception()
    if ex is None:
        return None
    from tenacity import RetryError

    if isinstance(ex, RetryError) and ex.__cause__ is not None:
        return ex.__cause__
    return ex


def _response_status_code(response: object) -> int | None:
    """HTTP status from an exception's `response`, object- or mapping-shaped.

    The AWS providers raise `botocore.exceptions.ClientError`, whose `response` is
    a mapping rather than an httpx/requests object, so the attribute probe misses
    it: Bedrock's status sits under `ResponseMetadata.HTTPStatusCode`, while
    SageMaker classifies retries on a top-level `OriginalStatusCode` (see
    `sagemaker.should_retry`), which therefore takes precedence.
    """
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status

    if not isinstance(response, Mapping):
        return None

    original = response.get("OriginalStatusCode")
    if isinstance(original, int):
        # SageMaker reports a container timeout as 0, which is not an HTTP status
        # — surface it as unknown rather than passing it off as one.
        return original if original != 0 else None

    metadata = response.get("ResponseMetadata")
    if isinstance(metadata, Mapping):
        http_status = metadata.get("HTTPStatusCode")
        if isinstance(http_status, int):
            return http_status
    return None


def _status_code(ex: BaseException) -> int | None:
    """HTTP status from a provider exception: status_code → response → code.

    `code` is accepted only when it's an int (google-genai `APIError.code`);
    OpenAI/Anthropic `code` is a string error slug (e.g. "rate_limit_exceeded")
    that must not leak into this int field.
    """
    for value in (
        getattr(ex, "status_code", None),
        _response_status_code(getattr(ex, "response", None)),
        getattr(ex, "code", None),
    ):
        if isinstance(value, int):
            return value
    return None


def retry_error_type_status(retry_state: RetryCallState) -> RetryErrorInfo:
    """Extract the exception type name and HTTP status code from a retry state."""
    ex = _retry_exception(retry_state)
    if ex is None:
        return RetryErrorInfo(None, None)
    return RetryErrorInfo(type(ex).__name__, _status_code(ex))


def retry_error_summary(retry_state: RetryCallState) -> str:
    """Build a compact suffix like " [RateLimitError 429]" from a retry state, or ""."""
    ex = _retry_exception(retry_state)
    if ex is None:
        return ""

    parts = [type(ex).__name__]
    status = _status_code(ex)
    if status is not None:
        parts.append(str(status))
    # non-int `code` is a string error slug (e.g. "rate_limit_exceeded"); an int
    # `code` is already surfaced as the status above.
    code = getattr(ex, "code", None)
    if code is not None and not isinstance(code, int):
        parts.append(str(code))
    return f" [{' '.join(parts)}]"


def backoff_multiplier(value: float) -> dict[str, float]:
    """Backoff multiplier argument for tenacity's `wait_exponential_jitter`.

    Use as `wait_exponential_jitter(**backoff_multiplier(3), ...)`. tenacity
    9.2.1 added `multiplier` and deprecated `initial` (a DeprecationWarning is
    emitted when `initial` is not 1); earlier releases accept only `initial`.
    Both names give the same waits.
    """
    return {_backoff_multiplier_keyword(): value}


@functools.cache
def _backoff_multiplier_keyword() -> str:
    from tenacity import wait_exponential_jitter

    parameters = inspect.signature(wait_exponential_jitter).parameters
    return "multiplier" if "multiplier" in parameters else "initial"
