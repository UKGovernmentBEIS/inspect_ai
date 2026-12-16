"""Agent bridge error types and helpers for forwarding provider errors.

The sandbox model proxy (a separate, shipped binary that cannot import
`inspect_ai`) forwards provider errors to the proxied agent instead of crashing.
The host side serializes the error into the RPC `result` channel under
`PROVIDER_ERROR_KEY`; the proxy detects that key and emits a provider-dialect
error response.

`PROVIDER_ERROR_KEY` is mirrored as a literal in the proxy
(`inspect_sandbox_tools/_agent_bridge/proxy.py`) since the proxy cannot import
this module — keep the two in sync.
"""

from pydantic import JsonValue
from typing_extensions import NotRequired, TypedDict

from inspect_ai._util.http import status_code_of
from inspect_ai.model._model import ModelGenerateError

PROVIDER_ERROR_KEY = "__inspect_provider_error__"
"""Reserved result key marking an RPC result as a forwardable provider error.

Mirrored as a literal in the sandbox proxy; keep both in sync.
"""

CONTEXT_LENGTH_EXCEEDED_CODE = "context_length_exceeded"
"""Structured error code marking a provider-rejected oversized prompt.

Mirrored as a literal in the sandbox proxy; keep both in sync.
"""

CONTEXT_LENGTH_EXCEEDED_MESSAGE = "Context length exceeded."
"""Generic fallback message when a response filter clears a rejected overflow reply."""


class BridgePolicyError(Exception):
    """A bridged request asked for something the bridge is configured to withhold.

    Carries `status_code` so `provider_error_payload()` reports a 400 rather than
    an unrecoverable status — a policy denial is a deterministic client error, not
    a bug in our request translation, and should not be logged with a traceback.
    """

    status_code = 400


class BridgeContextLengthError(ModelGenerateError):
    """A bridged request was rejected by the provider for exceeding its context window.

    Providers convert context-window rejections into a `ModelOutput` with
    `stop_reason="model_length"` and `error` set so Inspect's native agents can
    observe them without catching provider-specific exceptions. Bridged
    scaffolds speak a provider HTTP dialect where `model_length` renders as an
    output-token limit (`max_tokens` / `length` / `MAX_TOKENS`), preventing
    scaffolds such as Claude Code from triggering context compaction.

    Raising this error lets the bridge forward a 400 overflow error in the
    agent's own API dialect (Anthropic `prompt is too long`, OpenAI
    `context_length_exceeded`, Google `INVALID_ARGUMENT`).
    """

    error_code = CONTEXT_LENGTH_EXCEEDED_CODE

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=400, provider_message=message)


class ResponseFilterError(Exception):
    """A `response_filter` raised or returned an invalid output (see `ModelResponseFilter`).

    When the filter raised, what it raised is `__cause__` and the message starts
    with the underlying exception's type.
    """


class ProviderErrorPayload(TypedDict):
    """Forwardable provider-error detail carried under `PROVIDER_ERROR_KEY`."""

    status: int | None
    message: str
    code: NotRequired[str]
    body: NotRequired[JsonValue]


def provider_error_payload(ex: Exception) -> ProviderErrorPayload:
    """Extract a forwardable provider-error payload from an exception.

    The retry layer raises ``RetryError`` after retries exhaust. Prefer its
    explicit cause, then its final failed attempt, so callers receive the
    originating provider error rather than a tenacity representation.
    """
    from tenacity import RetryError

    if isinstance(ex, RetryError):
        if isinstance(ex.__cause__, Exception):
            ex = ex.__cause__
        elif ex.last_attempt.done():
            attempt_error = ex.last_attempt.exception()
            if isinstance(attempt_error, Exception):
                ex = attempt_error

    message = getattr(ex, "provider_message", None) or str(ex)
    payload = ProviderErrorPayload(status=status_code_of(ex), message=message)
    error_code = getattr(ex, "error_code", None)
    if isinstance(error_code, str) and error_code:
        payload["code"] = error_code

    try:
        from openai import APIStatusError
    except ImportError:
        return payload

    seen: set[int] = set()
    provider_error: Exception | None = ex
    while provider_error is not None and id(provider_error) not in seen:
        seen.add(id(provider_error))
        if isinstance(provider_error, APIStatusError) and isinstance(
            provider_error.body, dict
        ):
            body = provider_error.body
            body_message = body.get("message")
            if isinstance(body_message, str):
                payload["message"] = body_message
            payload["body"] = body
            return payload
        provider_error = (
            provider_error.__cause__
            if isinstance(provider_error.__cause__, Exception)
            else None
        )

    return payload
