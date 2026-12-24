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

import ast
import json
import re
from typing import Any, NamedTuple

from openai.types.chat import ChatCompletion
from pydantic import JsonValue

from .._model_output import ModelOutput, StopDetails
from .._openai import CONTEXT_LENGTH_EXCEEDED_MESSAGE, openai_refusal_model_output

CONTEXT_WINDOW_MARKERS = (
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

# the proxy appends routing details after the upstream message (raw or JSON-escaped)
_TRAILER_ANY = re.compile(
    r"(?:\r?\n|(?:\\r)?\\n)+(?:model=|LiteLLM: model group |"
    r"Available Model Group Fallbacks=|Set 'context_window_fallback')"
    r"|\. Received Model Group="
)
# `Error code: 400 - ` from `str(openai.APIStatusError)`
_STATUS_PREFIX = re.compile(r"Error code:[ \t]*\d+[ \t]*-[ \t]*")
# `litellm.BadRequestError: ContextWindowExceededError: ` ...
_ERROR_CLASSES = re.compile(r"(?:(?:litellm\.)?\w+Error:[ \t]*)+")
_SINGLE_ERROR_CLASS = re.compile(r"((?:litellm\.)?\w+Error):[ \t]*")
# non-400/422 LiteLLM error classes that must not be reclassified as refusals
_NON_BAD_REQUEST_CLASS_NAMES = frozenset(
    {
        "permissiondeniederror",
        "authenticationerror",
        "ratelimiterror",
        "internalservererror",
        "serviceunavailableerror",
        "apitimeouterror",
        "apiconnectionerror",
        "notfounderror",
    }
)
# `AnthropicError - `, `BedrockException: us-east-1 - `, `OpenAIException: {...}`
_PROVIDER_PREFIX = re.compile(
    r"(\w+(?:Exception|Error))\b"
    r"(?:[^\n{]*?[ \t]-[ \t]*|:[ \t]*(?:\r?\n[ \t]*)?(?=[{\[]|b['\"]|\"[ \t]*[{\[]))"
)
_BYTES_REPR = re.compile(r"^b(['\"])(.*)\1$", re.DOTALL)
_JSON_DECODER = json.JSONDecoder(strict=False)


class _PrimarySplit(NamedTuple):
    primary: str
    trailer: str


class _PrefixSplit(NamedTuple):
    prefix: str
    rest: str
    classes: tuple[str, ...] = ()


class _DecodedDict(NamedTuple):
    body: dict[Any, Any]
    trailer: str
    classes: tuple[str, ...] = ()


class _OpenAIErrorFields(NamedTuple):
    code: str | None
    error_type: str | None


class PrimaryErrorDetails(NamedTuple):
    message: str
    param: str | None


class _JsonErrorFields(NamedTuple):
    message: str | None
    nested_body: dict[Any, Any] | None
    code: str | None
    error_type: str | None
    param: str | None
    has_message_key: bool
    has_code_key: bool
    has_provider_specific_fields: bool
    psf_has_code: bool


class _ParsedLiteLLMError(NamedTuple):
    trusted_classes: tuple[str, ...]
    primary_message: str
    code: str | None
    error_type: str | None
    param: str | None
    has_wrapped_body: bool
    has_message_key: bool
    has_code_key: bool
    has_provider_specific_fields: bool
    outer_has_fallback: bool
    inner_has_fallback: bool


def _split_primary(message: str) -> _PrimarySplit:
    """Split `message` into its primary error and any routing/fallback trailer."""
    parts = _TRAILER_ANY.split(message, maxsplit=1)
    return _PrimarySplit(parts[0], parts[1] if len(parts) > 1 else "")


def primary_error_details(
    message: str, *, fallback_param: str | None = None
) -> PrimaryErrorDetails:
    """Extract the primary error message and untainted `param`, excluding fallbacks."""
    parsed = _parse_litellm_error(message)
    has_fallback = parsed.outer_has_fallback or parsed.inner_has_fallback
    body_tainted = parsed.inner_has_fallback or (
        parsed.has_provider_specific_fields and has_fallback
    )
    if body_tainted:
        param = None
    elif parsed.param is not None:
        param = parsed.param
    elif has_fallback or parsed.has_provider_specific_fields:
        param = None
    else:
        param = fallback_param
    return PrimaryErrorDetails(message=parsed.primary_message, param=param)


def primary_error_message(message: str) -> str:
    """Keep the primary error message for matching, excluding fallback/wrapper fields."""
    return primary_error_details(message).message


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
    parsed = _parse_litellm_error(message)
    trusted_class_names = _trusted_exception_class_names(parsed)
    primary = parsed.primary_message
    primary_lowered = primary.lower()

    # Match explicit LiteLLM exception classes before broad upstream substrings
    # (e.g. `"input length"`) so a mapped refusal cannot be reclassified.
    if "litellm.contextwindowexceedederror" in trusted_class_names:
        content = upstream_message(message, fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="model_length",
            error=content,
        )
    if any(marker in trusted_class_names for marker in CONTENT_POLICY_MARKERS):
        content = upstream_message(message)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="content_filter",
            stop_details=StopDetails(type="refusal", explanation=content),
        )
    if xai and any(marker in primary_lowered for marker in XAI_REFUSAL_MARKERS):
        content = upstream_message(message)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="content_filter",
            stop_details=StopDetails(type="refusal", explanation=content),
        )
    if not openai_classification or _has_non_bad_request_class(trusted_class_names):
        return None
    if any(marker in primary_lowered for marker in CONTEXT_WINDOW_MARKERS):
        content = upstream_message(message, fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE)
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="model_length",
            error=content,
        )

    effective = _effective_openai_error_fields(parsed, code=code, error_type=error_type)
    # Use the shared OpenAI classifier directly. The inherited HTTP and
    # stream handlers would re-scan str(ex) or ex.message including fallbacks.
    return openai_refusal_model_output(
        model_name,
        effective.code,
        effective.error_type,
        primary,
        upstream_message(
            message,
            fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE
            if effective.code == "context_length_exceeded"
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


def _split_prefix(text: str) -> _PrefixSplit:
    """Split leading LiteLLM/provider/status prefixes and record exact class names."""
    pos = 0
    length = len(text)
    classes: list[str] = []
    while pos < length and text[pos] in " \t":
        pos += 1
    while pos < length:
        advanced = False
        status_match = _STATUS_PREFIX.match(text, pos)
        if status_match and status_match.end() > pos:
            pos = status_match.end()
            advanced = True
        else:
            class_match = _SINGLE_ERROR_CLASS.match(text, pos)
            if class_match and class_match.end() > pos:
                classes.append(class_match.group(1).lower())
                pos = class_match.end()
                advanced = True
            else:
                provider_match = _PROVIDER_PREFIX.match(text, pos)
                if provider_match and provider_match.end() > pos:
                    classes.append(provider_match.group(1).lower())
                    pos = provider_match.end()
                    advanced = True
        if not advanced:
            break
        while pos < length and text[pos] in " \t":
            pos += 1
        # Allow a newline between stacked prefixes (or before a wrapped body),
        # while preserving routing/fallback trailers that begin on a new line.
        if (
            pos < length
            and text[pos] in "\r\n"
            and _TRAILER_ANY.match(text, pos) is None
        ):
            nl_pos = pos
            while nl_pos < length and text[nl_pos] in " \t\r\n":
                nl_pos += 1
            if nl_pos < length and (
                text[nl_pos] in '{["'
                or text.startswith(("b'", 'b"'), nl_pos)
                or _STATUS_PREFIX.match(text, nl_pos) is not None
                or _SINGLE_ERROR_CLASS.match(text, nl_pos) is not None
                or _PROVIDER_PREFIX.match(text, nl_pos) is not None
            ):
                pos = nl_pos
    return _PrefixSplit(prefix=text[:pos], rest=text[pos:], classes=tuple(classes))


def _is_empty_or_trailer(after: str) -> bool:
    stripped_all = after.strip()
    if not stripped_all:
        return True
    stripped = after.lstrip(" \t")
    if _TRAILER_ANY.match(stripped) is not None:
        return True
    if stripped.startswith(".") and _TRAILER_ANY.match(stripped[1:]) is not None:
        return True
    return stripped_all.startswith(". Received Model Group=")


def _is_strict_error_envelope(obj: dict[Any, Any]) -> bool:
    return (
        isinstance(obj.get("error"), dict)
        or isinstance(obj.get("detail"), dict)
        or "provider_specific_fields" in obj
    )


def _is_error_envelope_dict(obj: dict[Any, Any]) -> bool:
    return (
        _is_strict_error_envelope(obj)
        or isinstance(obj.get("detail"), str)
        or "message" in obj
        or ("error" in obj and "code" in obj)
    )


def _scan_quoted_literal_end(text: str, start: int, quote: str) -> int | None:
    """Return index of the matching unescaped closing `quote` starting at `start`."""
    i = start
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i
        i += 1
    return None


def _scan_brace_end(text: str, start: int = 0) -> int | None:
    """Return index of the `}` matching `{` at `start`, tracking quoted strings."""
    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    i = start
    length = len(text)
    in_quote: str | None = None
    while i < length:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return None


def _decode_json_prefix(text: str) -> _DecodedDict | None:
    try:
        obj, end = _JSON_DECODER.raw_decode(text)
    except ValueError:
        return None
    if isinstance(obj, list):
        if len(obj) == 0 or not isinstance(obj[0], dict):
            return None
        obj = obj[0]
    if not isinstance(obj, dict):
        return None
    after = text[end:]
    if not _is_empty_or_trailer(after) and not _is_strict_error_envelope(obj):
        return None
    return _DecodedDict(body=obj, trailer=after)


def _decode_python_dict_prefix(text: str) -> _DecodedDict | None:
    """Decode a Python error-dict repr (e.g. from `str(openai.APIStatusError)`).

    Accepts only error-envelope mappings (`"error"` is a dict, `"detail"` is a
    dict/str, `"message"` or `"provider_specific_fields"` is present, or xAI's
    `{"code": ..., "error": ...}`) so plain single-quoted snippets stay on the
    unstructured path.
    """
    end = _scan_brace_end(text, 0)
    if end is None:
        return None
    candidate = text[: end + 1]
    after = text[end + 1 :]
    try:
        obj = ast.literal_eval(candidate)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    if not isinstance(obj, dict) or not _is_error_envelope_dict(obj):
        return None
    if not _is_empty_or_trailer(after) and not _is_strict_error_envelope(obj):
        return None
    return _DecodedDict(body=obj, trailer=after)


def _decode_bytes_literal_dict(stripped: str) -> _DecodedDict | None:
    """Decode a Python `b'...'`/`b"..."` bytes literal wrapping a JSON/dict body."""
    quote = stripped[1]
    end = _scan_quoted_literal_end(stripped, 2, quote)
    if end is not None:
        after = stripped[end + 1 :]
        literal = stripped[: end + 1]
        try:
            raw_bytes = ast.literal_eval(literal)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            raw_bytes = None
        if isinstance(raw_bytes, bytes):
            decoded_text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
            parsed = _decode_json_prefix(decoded_text) or _decode_python_dict_prefix(
                decoded_text
            )
            if parsed is not None and (
                _is_empty_or_trailer(after) or _is_strict_error_envelope(parsed.body)
            ):
                return _DecodedDict(body=parsed.body, trailer=parsed.trailer + after)
    # Fallback for unescaped inner quotes (e.g. `b'{"error": "..."}'` where JSON
    # itself wasn't escaped as a valid Python bytes literal).
    start = 2
    while start < len(stripped) and stripped[start].isspace():
        start += 1
    for bom in ("\\xef\\xbb\\xbf", "\ufeff"):
        if stripped.startswith(bom, start):
            start += len(bom)
            while start < len(stripped) and stripped[start].isspace():
                start += 1
            break
    try:
        obj, json_end = _JSON_DECODER.raw_decode(stripped, start)
    except ValueError:
        obj = None
        json_end = 0
    if isinstance(obj, list) and len(obj) > 0 and isinstance(obj[0], dict):
        obj = obj[0]
    if isinstance(obj, dict):
        close = json_end
        while close < len(stripped) and stripped[close].isspace():
            close += 1
        if close < len(stripped) and stripped[close] == quote:
            after = stripped[close + 1 :]
            if _is_empty_or_trailer(after) or _is_strict_error_envelope(obj):
                return _DecodedDict(body=obj, trailer=after)
        close_quote = stripped.rfind(quote)
        if close_quote >= close:
            inner_after = stripped[json_end:close_quote]
            outer_after = stripped[close_quote + 1 :]
            if (
                _is_empty_or_trailer(inner_after) or _is_strict_error_envelope(obj)
            ) and (_is_empty_or_trailer(outer_after) or _is_strict_error_envelope(obj)):
                return _DecodedDict(body=obj, trailer=inner_after + outer_after)
    return None


def _decode_json_string_dict(stripped: str, *, _depth: int = 0) -> _DecodedDict | None:
    """Decode a double-encoded JSON string wrapping a JSON/dict error body."""
    if _depth >= 4:
        return None
    try:
        inner, end = _JSON_DECODER.raw_decode(stripped)
    except ValueError:
        return None
    if not isinstance(inner, str):
        return None
    after = stripped[end:]
    inner_text = inner.lstrip("\ufeff").strip()
    inner_split = _split_prefix(inner_text)
    parsed = _decode_wrapped_dict(inner_split.rest, _depth=_depth + 1)
    if parsed is not None and (
        _is_empty_or_trailer(after) or _is_strict_error_envelope(parsed.body)
    ):
        return _DecodedDict(
            body=parsed.body,
            trailer=parsed.trailer + after,
            classes=(*inner_split.classes, *parsed.classes),
        )
    return None


def _decode_wrapped_dict(rest: str, *, _depth: int = 0) -> _DecodedDict | None:
    """Decode a leading JSON, JSON-string, `b'...'` JSON, or Python error-dict wrapper."""
    if _TRAILER_ANY.match(rest.lstrip(" \t")):
        return None
    stripped = rest.lstrip()
    if stripped.startswith("\ufeff"):
        stripped = stripped.lstrip("\ufeff").lstrip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        return _decode_json_prefix(stripped) or _decode_python_dict_prefix(stripped)
    if stripped.startswith("["):
        return _decode_json_prefix(stripped)
    if stripped.startswith(("b'", 'b"')):
        return _decode_bytes_literal_dict(stripped)
    if stripped.startswith('"'):
        return _decode_json_string_dict(stripped, _depth=_depth)
    return None


def _parse_litellm_error(message: str) -> _ParsedLiteLLMError:
    """Parse a LiteLLM error into trusted classes, primary text, and body fields.

    Wrapped JSON/dict bodies are parsed before splitting routing trailers so
    sibling or fallback fields (such as `provider_specific_fields`) never leak
    into the primary message regardless of key order.
    """
    trusted_classes: list[str] = []
    outer_has_fallback = False
    inner_has_fallback = False
    has_wrapped_body = False
    has_message_key = False
    has_code_key = False
    has_provider_specific_fields = False
    code: str | None = None
    error_type: str | None = None
    param: str | None = None

    current = message
    pending_body: dict[Any, Any] | None = None
    for _ in range(8):
        if pending_body is not None:
            decoded = _DecodedDict(body=pending_body, trailer="")
            pending_body = None
        else:
            prefix_split = _split_prefix(current)
            if prefix_split.classes:
                trusted_classes.extend(prefix_split.classes)
            maybe_decoded = _decode_wrapped_dict(prefix_split.rest)
            if maybe_decoded is None:
                primary, trailer = _split_primary(prefix_split.rest)
                if _has_fallback_failure(trailer):
                    if has_wrapped_body:
                        inner_has_fallback = True
                    else:
                        outer_has_fallback = True
                primary_stripped = primary.strip()
                bytes_match = _BYTES_REPR.match(primary_stripped)
                if bytes_match:
                    primary = bytes_match.group(2)
                return _ParsedLiteLLMError(
                    trusted_classes=tuple(trusted_classes),
                    primary_message=primary.strip() if has_wrapped_body else primary,
                    code=code,
                    error_type=error_type,
                    param=param,
                    has_wrapped_body=has_wrapped_body,
                    has_message_key=has_message_key,
                    has_code_key=has_code_key,
                    has_provider_specific_fields=has_provider_specific_fields,
                    outer_has_fallback=outer_has_fallback,
                    inner_has_fallback=inner_has_fallback,
                )
            decoded = maybe_decoded
            if decoded.classes:
                trusted_classes.extend(decoded.classes)

        if _has_fallback_failure(decoded.trailer):
            if has_wrapped_body:
                inner_has_fallback = True
            else:
                outer_has_fallback = True

        fields = _extract_dict_error_fields(decoded.body)
        outer_had_psf = has_wrapped_body and has_provider_specific_fields
        has_wrapped_body = True
        has_message_key = fields.has_message_key
        has_code_key = has_code_key or fields.has_code_key
        has_provider_specific_fields = (
            has_provider_specific_fields or fields.has_provider_specific_fields
        )
        if fields.psf_has_code:
            code = None
        elif fields.has_code_key:
            code = fields.code
        elif outer_had_psf:
            # Outer wrapper carried `provider_specific_fields`; do not carry its
            # `code` over an inner primary body that omitted `code`.
            code = None
        error_type = fields.error_type or error_type
        param = fields.param or param

        if fields.nested_body is not None:
            pending_body = fields.nested_body
            continue

        if fields.message is None:
            return _ParsedLiteLLMError(
                trusted_classes=tuple(trusted_classes),
                primary_message="",
                code=code,
                error_type=error_type,
                param=param,
                has_wrapped_body=True,
                has_message_key=has_message_key,
                has_code_key=has_code_key,
                has_provider_specific_fields=has_provider_specific_fields,
                outer_has_fallback=outer_has_fallback,
                inner_has_fallback=inner_has_fallback,
            )

        inner_split = _split_prefix(fields.message)
        if _decode_wrapped_dict(inner_split.rest) is not None:
            current = fields.message
            continue

        inner_primary, inner_trailer = _split_primary(fields.message)
        if _has_fallback_failure(inner_trailer):
            inner_has_fallback = True
        return _ParsedLiteLLMError(
            trusted_classes=tuple(trusted_classes),
            primary_message=inner_primary.strip(),
            code=code,
            error_type=error_type,
            param=param,
            has_wrapped_body=True,
            has_message_key=has_message_key,
            has_code_key=has_code_key,
            has_provider_specific_fields=has_provider_specific_fields,
            outer_has_fallback=outer_has_fallback,
            inner_has_fallback=inner_has_fallback,
        )

    # Pathologically deep (>8 layers) wrapped payload: fail closed rather than
    # leaking unparsed JSON/dict text (and any sibling fields) into matchers.
    return _ParsedLiteLLMError(
        trusted_classes=tuple(trusted_classes),
        primary_message="",
        code=None,
        error_type=None,
        param=None,
        has_wrapped_body=True,
        has_message_key=has_message_key,
        has_code_key=has_code_key,
        has_provider_specific_fields=True,
        outer_has_fallback=outer_has_fallback,
        inner_has_fallback=inner_has_fallback,
    )


def _trusted_exception_class_names(parsed: _ParsedLiteLLMError) -> frozenset[str]:
    """Exact lowercased leading exception classes from prefix and primary message."""
    leading = _split_prefix(parsed.primary_message).classes
    return frozenset((*parsed.trusted_classes, *leading))


def _has_non_bad_request_class(trusted_class_names: frozenset[str]) -> bool:
    return any(
        cls.removeprefix("litellm.") in _NON_BAD_REQUEST_CLASS_NAMES
        for cls in trusted_class_names
    )


def _effective_openai_error_fields(
    parsed: _ParsedLiteLLMError,
    *,
    code: str | None,
    error_type: str | None,
) -> _OpenAIErrorFields:
    """Select untainted OpenAI `code`/`type` fields for fallback classification."""
    has_fallback = parsed.outer_has_fallback or parsed.inner_has_fallback
    if parsed.has_wrapped_body:
        body_tainted = parsed.inner_has_fallback or (
            parsed.has_provider_specific_fields and has_fallback
        )
        if body_tainted:
            effective_type = (
                "invalid_request_error"
                if "invalid_request_error" in (parsed.error_type, error_type)
                else None
            )
            return _OpenAIErrorFields(code=None, error_type=effective_type)
        if parsed.outer_has_fallback:
            return _OpenAIErrorFields(code=parsed.code, error_type=parsed.error_type)
        if parsed.has_provider_specific_fields:
            effective_type = parsed.error_type or (
                "invalid_request_error"
                if error_type == "invalid_request_error"
                else None
            )
            return _OpenAIErrorFields(code=parsed.code, error_type=effective_type)
        effective_code = parsed.code if parsed.has_code_key else (parsed.code or code)
        effective_type = parsed.error_type or error_type
        return _OpenAIErrorFields(code=effective_code, error_type=effective_type)

    if has_fallback:
        return _OpenAIErrorFields(
            code=None,
            error_type=(
                "invalid_request_error"
                if error_type == "invalid_request_error"
                else None
            ),
        )
    return _OpenAIErrorFields(code=code, error_type=error_type)


def upstream_message(message: str, *, fallback: str | None = None) -> str:
    """The upstream provider's message within a LiteLLM error message.

    Removes the routing trailer, LiteLLM's error class and provider prefixes,
    and the JSON (or bytes) wrapper of an upstream error body. Returns
    `fallback` when provided and nothing is left; otherwise returns the
    trailer-stripped message so routing details are never preserved.
    """
    parsed = _parse_litellm_error(message)
    if parsed.has_wrapped_body and (
        parsed.primary_message
        or parsed.has_message_key
        or parsed.has_provider_specific_fields
    ):
        if parsed.primary_message:
            return parsed.primary_message
        if fallback is not None:
            return fallback
        return ""
    extracted = parsed.primary_message.strip()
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


def _psf_flags(mapping: dict[Any, Any]) -> tuple[bool, bool]:
    """Return `(has_nonempty_psf, psf_has_code)` for an error mapping."""
    psf = mapping.get("provider_specific_fields")
    if not psf:
        return False, False
    return True, isinstance(psf, dict) and bool(psf.get("code"))


def _extract_dict_error_fields(body: dict[Any, Any]) -> _JsonErrorFields:
    error = body.get("error")
    detail = body.get("detail")
    outer_psf, outer_psf_code = _psf_flags(body)
    has_provider_specific_fields = outer_psf
    if isinstance(error, dict):
        # `{"error": {"message": ..., "code": ..., "type": ...}}`
        message = error.get("message")
        code = error.get("code")
        error_type = error.get("type")
        param = error.get("param")
        has_message_key = "message" in error
        has_code_key = "code" in error
        inner_psf, inner_psf_code = _psf_flags(error)
        has_provider_specific_fields = outer_psf or inner_psf
        # Only taint `code` when `provider_specific_fields.code` lives on the
        # same mapping that supplied `code`.
        psf_has_code = inner_psf_code
    elif isinstance(detail, dict):
        # FastAPI / proxy `{"detail": {"message": ..., "code": ..., "type": ...}}`
        message = detail.get("message")
        detail_code = detail.get("code")
        code = detail_code or body.get("code")
        error_type = detail.get("type") or body.get("type")
        param = detail.get("param") or body.get("param")
        has_message_key = "message" in detail
        has_code_key = "code" in detail or "code" in body
        inner_psf, inner_psf_code = _psf_flags(detail)
        has_provider_specific_fields = outer_psf or inner_psf
        psf_has_code = inner_psf_code if detail_code else outer_psf_code
    else:
        # `{"error": "Bad Request", "message": ...}`, xAI's
        # `{"code": ..., "error": "..."}`, FastAPI's `{"detail": "..."}`,
        # or `{"errors": [{"message": "..."}]}`.
        message = body.get("message") or (error if isinstance(error, str) else None)
        if message is None and isinstance(detail, str):
            message = detail
        if message is None:
            errors = body.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                first_msg = errors[0].get("message")
                if isinstance(first_msg, (str, dict)):
                    message = first_msg
        code = body.get("code")
        error_type = body.get("type")
        param = body.get("param")
        has_message_key = isinstance(message, (str, dict)) or (
            message is None and ("message" in body or "error" in body)
        )
        has_code_key = "code" in body
        psf_has_code = outer_psf_code
    nested_body = message if isinstance(message, dict) else None
    return _JsonErrorFields(
        message=message if isinstance(message, str) and message else None,
        nested_body=nested_body,
        code=code if isinstance(code, str) and code else None,
        error_type=error_type if isinstance(error_type, str) and error_type else None,
        param=param if isinstance(param, str) and param else None,
        has_message_key=has_message_key,
        has_code_key=has_code_key,
        has_provider_specific_fields=has_provider_specific_fields,
        psf_has_code=psf_has_code,
    )
