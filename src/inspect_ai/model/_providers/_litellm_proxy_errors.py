"""Recognize context window and content policy errors from a LiteLLM proxy.

The proxy sets an error's `code` to its HTTP status (e.g. `"400"`), so the
code-based matching Inspect uses for OpenAI errors never fires. The error
class LiteLLM mapped the upstream error to survives only as a prefix of the
message (`litellm.ContextWindowExceededError: ...`). Some upstream errors
reach the client without that prefix: messages LiteLLM does not recognize
(OpenAI's current context window message, Moonshot's), and errors on paths
that skip LiteLLM's mapping (Gemini chat streaming), so the upstream
provider's wording is matched as well.
"""

import json
import re
from typing import Any, NamedTuple

from openai.types.chat import ChatCompletion
from pydantic import JsonValue

from .._model_output import ModelOutput, StopDetails
from .._openai import CONTEXT_LENGTH_EXCEEDED_MESSAGE, openai_refusal_model_output

CONTEXT_WINDOW_MARKERS = (
    "litellm.contextwindowexceedederror",
    "context_length_exceeded",
    "maximum context length",  # openai (legacy), deepseek, vllm
    "exceeds the context window",  # openai
    "prompt is too long",  # anthropic, fireworks
    "input is too long",  # bedrock
    "exceeds the maximum number of tokens allowed",  # gemini
    "exceeded model token limit",  # moonshot
    "input_too_large",  # xai
    "input length",  # deepinfra, bedrock
)

CONTENT_POLICY_MARKERS = ("litellm.contentpolicyviolationerror",)

XAI_REFUSAL_MARKERS = (
    # the grok provider's markers; LiteLLM does not map xAI refusals.
    # `safety_check` alone also appears in OpenAI's computer use fields
    # (`acknowledged_safety_checks`), so these apply only to xAI models
    "safety_check",
    "can't help with that request",
)

# the proxy appends routing details after the upstream message
_TRAILER = re.compile(r"\n+(?:model=|LiteLLM: model group )")
# same trailer when newlines are literal `\n` escapes (inside JSON or reprs)
_TRAILER_ANY = re.compile(r"(?:\n|\\n)+(?:model=|LiteLLM: model group )")
# `litellm.BadRequestError: ContextWindowExceededError: ` ...
_ERROR_CLASSES = re.compile(r"^(?:(?:litellm\.)?\w+Error:\s*)+")
# non-400/422 LiteLLM error classes that must not be reclassified as refusals
_NON_BAD_REQUEST_CLASSES = re.compile(
    r"\b(?:PermissionDenied|Authentication|RateLimit|InternalServer|"
    r"ServiceUnavailable|APITimeout|APIConnection|NotFound)Error\b",
    re.IGNORECASE,
)
# `AnthropicError - `, `BedrockException: Context Window Error - `
_PROVIDER_PREFIX = re.compile(r"^\w+(?:Exception|Error)\b[^-{]*-\s*")
_BYTES_REPR = re.compile(r"^b(['\"])(.*)\1$", re.DOTALL)


class _PrimarySplit(NamedTuple):
    primary: str
    trailer: str


class _JsonErrorFields(NamedTuple):
    message: str | None
    code: str | None
    error_type: str | None
    has_message_key: bool


def _split_primary(message: str) -> _PrimarySplit:
    """Split `message` into its primary error and any routing/fallback trailer."""
    parts = _TRAILER_ANY.split(message, maxsplit=1)
    return _PrimarySplit(parts[0], parts[1] if len(parts) > 1 else "")


def primary_error_message(message: str) -> str:
    """Keep the primary error's class for matching, excluding any fallback errors."""
    return _split_primary(message).primary


def _has_fallback_failure(trailer: str) -> bool:
    """Whether the routing trailer carries a failed fallback error.

    When a router fallback also fails (e.g. a streamed Responses refusal after
    an unrelated primary error), LiteLLM can copy the fallback's error code
    onto the outer response envelope.
    """
    return " also failed:" in trailer


def litellm_error_model_output(
    model_name: str,
    message: str,
    xai: bool = False,
    *,
    code: str | None = None,
    error_type: str | None = None,
    openai_classification: bool = True,
) -> ModelOutput | None:
    """Model output for a context window or content policy error, else None.

    Args:
        model_name: Model name for the output.
        message: The proxy's error message.
        xai: The model is an xAI model, whose refusals are recognized by
            `XAI_REFUSAL_MARKERS`.
        code: The SDK error code, if supplied.
        error_type: The SDK error type, if supplied.
        openai_classification: Whether to fall back to OpenAI's shared
            code/type classifier (`False` for HTTP 403 `PermissionDeniedError`
            so blocked API keys are not treated as refusals).
    """
    primary, trailer = _split_primary(message)
    lowered = primary.lower()
    # Match explicit LiteLLM exception classes before broad upstream substrings
    # (e.g. `"input length"`) so a mapped refusal cannot be reclassified.
    if "litellm.contextwindowexceedederror" in lowered:
        content = upstream_message(message, fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="model_length",
            error=content,
        )
    if any(marker in lowered for marker in CONTENT_POLICY_MARKERS):
        content = upstream_message(message)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="content_filter",
            stop_details=StopDetails(type="refusal", explanation=content),
        )
    if xai and any(marker in lowered for marker in XAI_REFUSAL_MARKERS):
        content = upstream_message(message)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="content_filter",
            stop_details=StopDetails(type="refusal", explanation=content),
        )
    if not openai_classification or _NON_BAD_REQUEST_CLASSES.search(primary):
        return None
    if any(marker in lowered for marker in CONTEXT_WINDOW_MARKERS):
        content = upstream_message(message, fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="model_length",
            error=content,
        )
    primary_fields = _primary_json_error_fields(message)
    if _has_fallback_failure(trailer):
        # When a router fallback also failed, LiteLLM can surface the fallback's
        # code/type on the outer envelope (e.g. `response.failed` on Responses
        # streaming). Use structured fields from the primary JSON body only when
        # that JSON body itself does not wrap the fallback failure; otherwise
        # ignore envelope code/type-only matches and keep `invalid_request_error`
        # only because its heuristic checks `primary`.
        primary_json_is_tainted = (
            primary_fields is not None
            and primary_fields.message is not None
            and _has_fallback_failure(_split_primary(primary_fields.message).trailer)
        )
        if primary_fields is not None and not primary_json_is_tainted:
            code = primary_fields.code
            error_type = primary_fields.error_type
        else:
            code = None
            if error_type != "invalid_request_error":
                error_type = None
    elif primary_fields is not None:
        code = primary_fields.code or code
        error_type = primary_fields.error_type or error_type
    # Use the shared OpenAI classifier directly. The inherited HTTP and
    # stream handlers would re-scan str(ex) or ex.message including fallbacks.
    return openai_refusal_model_output(
        model_name,
        code,
        error_type,
        primary,
        upstream_message(
            message,
            fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE
            if code == "context_length_exceeded"
            else None,
        ),
    )


def with_upstream_refusals(completion: ChatCompletion) -> ChatCompletion:
    """The completion with each message's upstream `refusal` restored.

    On non-streamed chat, LiteLLM moves the upstream `message.refusal` into
    `message.provider_specific_fields` and returns `refusal: null` (1.96 and
    later, every route), so the refusal would read as an empty response.
    Streamed deltas keep `refusal`.
    """
    choices = []
    for choice in completion.choices:
        message = choice.message
        fields = getattr(message, "provider_specific_fields", None)
        refusal = fields.get("refusal") if isinstance(fields, dict) else None
        if message.refusal is None and isinstance(refusal, str) and refusal:
            message = message.model_copy(update={"refusal": refusal})
            choice = choice.model_copy(update={"message": message})
        choices.append(choice)
    return completion.model_copy(update={"choices": choices})


def _unwrap_error_body(message: str) -> str:
    without_trailer = _TRAILER.split(message, maxsplit=1)[0]
    text = without_trailer.strip()
    text = _ERROR_CLASSES.sub("", text)
    text = _PROVIDER_PREFIX.sub("", text).strip()
    bytes_repr = _BYTES_REPR.match(text)
    if bytes_repr:
        text = bytes_repr.group(2)
    return text


def _primary_json_error_fields(message: str) -> _JsonErrorFields | None:
    text = _unwrap_error_body(message)
    fields = _json_error_fields(text)
    if fields is not None:
        return fields
    # Handle an escaped trailer appended outside a JSON or `b'...'` body.
    stripped = _TRAILER_ANY.split(text, maxsplit=1)[0].strip()
    if stripped == text:
        return None
    bytes_repr = _BYTES_REPR.match(stripped)
    if bytes_repr:
        stripped = bytes_repr.group(2)
    return _json_error_fields(stripped)


def upstream_message(message: str, *, fallback: str | None = None) -> str:
    """The upstream provider's message within a LiteLLM error message.

    Removes the routing trailer, LiteLLM's error class and provider prefixes,
    and the JSON (or bytes) wrapper of an upstream error body. Returns
    `fallback` when provided and nothing is left; otherwise returns the
    trailer-stripped message so routing details are never preserved.
    """
    text = _unwrap_error_body(message)
    json_fields = _primary_json_error_fields(message)
    if json_fields is not None and (
        json_fields.message is not None or json_fields.has_message_key
    ):
        extracted = (
            _TRAILER_ANY.split(json_fields.message, maxsplit=1)[0].strip()
            if json_fields.message is not None
            else ""
        )
        if extracted:
            return extracted
        if fallback is not None:
            return fallback
        return ""
    extracted = _TRAILER_ANY.split(text, maxsplit=1)[0].strip()
    if extracted:
        return extracted
    if fallback is not None:
        return fallback
    return _TRAILER_ANY.split(message, maxsplit=1)[0]


def sanitize_litellm_error_response(
    response: dict[str, JsonValue], fallback: str | None = None
) -> dict[str, JsonValue]:
    """Strip LiteLLM routing details from a recorded `ModelCall` error response."""

    def _sanitize(key: str | None, value: JsonValue) -> JsonValue:
        if isinstance(value, str):
            if (
                key in ("message", "body")
                or _TRAILER_ANY.search(value)
                or _ERROR_CLASSES.match(value)
            ):
                return upstream_message(value, fallback=fallback)
            return value
        if isinstance(value, list):
            return [_sanitize(None, item) for item in value]
        if isinstance(value, dict):
            return {k: _sanitize(k, v) for k, v in value.items()}
        return value

    return {k: _sanitize(k, v) for k, v in response.items()}


def _json_error_fields(text: str) -> _JsonErrorFields | None:
    try:
        body: Any = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error", body)
    if isinstance(error, dict):
        # `{"error": {"message": ..., "code": ..., "type": ...}}`
        message = error.get("message")
        code = error.get("code")
        error_type = error.get("type")
        has_message_key = "message" in error
    else:
        # `{"error": "Bad Request", "message": ...}`, or xAI's
        # `{"code": ..., "error": "..."}` with the message in `error`
        message = body.get("message") or error
        code = body.get("code")
        error_type = body.get("type")
        has_message_key = isinstance(message, str) or (
            message is None and ("message" in body or "error" in body)
        )
    return _JsonErrorFields(
        message=message if isinstance(message, str) and message else None,
        code=code if isinstance(code, str) and code else None,
        error_type=error_type if isinstance(error_type, str) and error_type else None,
        has_message_key=has_message_key,
    )
