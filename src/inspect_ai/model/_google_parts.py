"""Conversion of Gemini `Part`s to Inspect content and tool calls.

`google_part` reads a part once, from the google-genai SDK's `Part` or from the
JSON a Gemini client sends (camelCase or snake_case), into a `GooglePart`.
`parts_to_inspect_content` converts a model turn's parts. The `google`
provider, `messages_from_google()` and the Google agent bridge all use them.

google-genai is an optional dependency, so it is not imported at module level.
"""

import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from logging import getLogger
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias, TypeVar

from pydantic import JsonValue
from pydantic.alias_generators import to_camel
from shortuuid import uuid

from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
    ContentVideoFormat,
)
from inspect_ai._util.images import as_data_uri
from inspect_ai.model._providers._google_computer_use_name import (
    GEMINI_COMPUTER_ACTIONS,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_COMPUTER_ACTION_KEY,
    GEMINI_COMPUTER_ARGS_KEY,
    GEMINI_FUNCTION_CALL_ID_KEY,
    GEMINI_FUNCTION_KEY,
)
from inspect_ai.tool._tool_call import ToolCall

if TYPE_CHECKING:
    from google.genai.types import Part

logger = getLogger(__name__)

# a part as `google_part` reads it
PartT = TypeVar("PartT", "Part", dict[str, Any])


@dataclass(frozen=True, kw_only=True)
class _SignedPart:
    thought_signature: bytes | str | None = None
    """The part's signature. A string is one a client sent that isn't base64."""


@dataclass(frozen=True, kw_only=True)
class TextPart(_SignedPart):
    text: str
    thought: bool = False


@dataclass(frozen=True, kw_only=True)
class InlineMediaPart(_SignedPart):
    mime_type: str
    data: bytes | None
    thought: bool = False


@dataclass(frozen=True, kw_only=True)
class FileMediaPart(_SignedPart):
    mime_type: str
    uri: str


@dataclass(frozen=True, kw_only=True)
class FunctionCallPart(_SignedPart):
    id: str | None
    name: str | None
    args: dict[str, Any]


@dataclass(frozen=True, kw_only=True)
class FunctionResponsePart(_SignedPart):
    id: str | None
    name: str | None
    response: Any


@dataclass(frozen=True, kw_only=True)
class ExecutableCodePart(_SignedPart):
    language: str | None
    code: str
    wire: dict[str, JsonValue]
    """The part's JSON, which replay sends back."""


@dataclass(frozen=True, kw_only=True)
class CodeExecutionResultPart(_SignedPart):
    outcome: str | None
    output: str
    wire: dict[str, JsonValue]
    """The part's JSON, which replay sends back."""


@dataclass(frozen=True, kw_only=True)
class ServerToolCallPart(_SignedPart):
    id: str | None
    tool_type: str | None
    args: dict[str, Any]
    wire: dict[str, JsonValue]
    """The part's JSON, which replay sends back."""


@dataclass(frozen=True, kw_only=True)
class ServerToolResponsePart(_SignedPart):
    id: str | None
    response: dict[str, Any] | None
    wire: dict[str, JsonValue]
    """The part's JSON, which replay sends back."""


@dataclass(frozen=True, kw_only=True)
class NoContentPart(_SignedPart):
    """A part with only a signature, or with nothing Inspect reads."""


GooglePart: TypeAlias = (
    TextPart
    | InlineMediaPart
    | FileMediaPart
    | FunctionCallPart
    | FunctionResponsePart
    | ExecutableCodePart
    | CodeExecutionResultPart
    | ServerToolCallPart
    | ServerToolResponsePart
    | NoContentPart
)


def google_part(part: "Part | Mapping[str, Any]") -> GooglePart:
    """Read a part from the SDK's `Part` or a client's JSON.

    Raises:
        ValueError: If a field in a client's JSON has the wrong type, or its
            media isn't base64.
    """
    signature = _signature(_field(part, "thought_signature"))

    if (call := _object(part, "function_call")) is not None:
        args = _field(call, "args")
        return FunctionCallPart(
            thought_signature=signature,
            id=_string(call, "id"),
            name=_string(call, "name"),
            args=args
            if isinstance(args, dict)
            else {}
            if args is None
            else {"value": args},
        )
    if (response := _object(part, "function_response")) is not None:
        return FunctionResponsePart(
            thought_signature=signature,
            id=_string(response, "id"),
            name=_string(response, "name"),
            response=_field(response, "response"),
        )
    if (tool_call := _object(part, "tool_call")) is not None:
        return ServerToolCallPart(
            thought_signature=signature,
            id=_string(tool_call, "id"),
            tool_type=_string(tool_call, "tool_type"),
            args=_dict(tool_call, "args") or {},
            wire=_wire(
                part, "tool_call", ("id", "tool_type", "tool_name", "args"), signature
            ),
        )
    if (tool_response := _object(part, "tool_response")) is not None:
        return ServerToolResponsePart(
            thought_signature=signature,
            id=_string(tool_response, "id"),
            response=_dict(tool_response, "response"),
            wire=_wire(
                part, "tool_response", ("id", "tool_type", "response"), signature
            ),
        )
    if (code := _object(part, "executable_code")) is not None:
        return ExecutableCodePart(
            thought_signature=signature,
            language=_string(code, "language"),
            code=_string(code, "code") or "",
            wire=_wire(part, "executable_code", ("id", "language", "code"), signature),
        )
    if (result := _object(part, "code_execution_result")) is not None:
        return CodeExecutionResultPart(
            thought_signature=signature,
            outcome=_string(result, "outcome"),
            output=_string(result, "output") or "",
            wire=_wire(
                part, "code_execution_result", ("id", "outcome", "output"), signature
            ),
        )
    if (blob := _object(part, "inline_data")) is not None:
        data = _field(blob, "data")
        return InlineMediaPart(
            thought_signature=signature,
            mime_type=_string(blob, "mime_type") or "",
            data=_media_bytes(data) if data is not None else None,
            thought=_field(part, "thought") is True,
        )
    if (file := _object(part, "file_data")) is not None:
        return FileMediaPart(
            thought_signature=signature,
            mime_type=_string(file, "mime_type") or "",
            uri=_string(file, "file_uri") or "",
        )
    text = _string(part, "text")
    thought = _field(part, "thought") is True
    if text is not None or (thought and signature):
        return TextPart(thought_signature=signature, text=text or "", thought=thought)
    return NoContentPart(thought_signature=signature)


_THOUGHT_KEY = "gemini_thought"


def is_gemini_thought(content: Content) -> bool:
    """Whether replay sends the content as a thought part of its own.

    True for a thought that came with a signature, which is not that of the
    part after it, and for media in a thought, such as a draft image, which
    Gemini rejects as an unsigned image if it isn't marked as a thought.
    """
    return isinstance(content.internal, dict) and _THOUGHT_KEY in content.internal


class InspectParts(NamedTuple):
    """A model turn's parts as Inspect content and tool calls."""

    content: list[Content]
    tool_calls: list[ToolCall]


def parts_to_inspect_content(
    parts: Sequence[GooglePart],
    *,
    allow_file_data: bool = False,
    computer_use: bool = False,
) -> InspectParts:
    """Convert a model turn's parts to Inspect content and tool calls.

    A signature is a redacted `ContentReasoning` before the content it came
    with, where replay reads it. When it follows a thought, or is on one, that
    reasoning has the signature and keeps the thought as its `summary`. One on
    a thought is marked as the thought's own (`is_gemini_thought`).

    Every function call has such a reasoning anchor, which names the call. One
    without a signature marks only the call's position: Gemini takes an
    unsigned call where the model made it and rejects it elsewhere, or with
    another part's signature.

    Args:
        parts: The turn's parts.
        allow_file_data: Convert `file_data` references. Inspect can't replay
            them, so they are otherwise skipped with a warning.
        computer_use: Read Gemini computer actions as calls to `computer`.
    """
    content: list[Content] = []
    tool_calls: list[ToolCall] = []
    # the last thought, while a signature that arrives next is its own
    thought: ContentReasoning | None = None

    def sign(signature: bytes | str, on_thought: bool = False) -> None:
        nonlocal thought
        if thought is None:
            signed = ContentReasoning(reasoning="")
            content.append(signed)
        else:
            signed = thought
            signed.summary = signed.reasoning
        signed.reasoning = signature_text(signature)
        signed.redacted = True
        if on_thought:
            signed.internal = {_THOUGHT_KEY: True}
        thought = None

    for i, part in enumerate(parts):
        match part:
            case TextPart(thought=True):
                if part.text or not part.thought_signature:
                    thought = ContentReasoning(reasoning=part.text)
                    content.append(thought)
                if part.thought_signature:
                    sign(part.thought_signature, on_thought=True)

            case TextPart():
                if part.thought_signature:
                    sign(part.thought_signature)
                content.append(ContentText(text=part.text))
                thought = None

            case InlineMediaPart() | FileMediaPart():
                if isinstance(part, FileMediaPart) and not allow_file_data:
                    logger.warning("Skipping file_data content in a Gemini response.")
                elif (media := media_content(part)) is not None:
                    if part.thought_signature:
                        sign(part.thought_signature)
                    if isinstance(part, InlineMediaPart) and part.thought:
                        media.internal = {_THOUGHT_KEY: True}
                    content.append(media)
                    thought = None

            case FunctionCallPart():
                if part.name is None:
                    continue
                call = _tool_call(part, computer_use)
                content.append(_call_anchor(part, call))
                tool_calls.append(call)
                thought = None

            case ExecutableCodePart():
                following = parts[i + 1] if i + 1 < len(parts) else None
                content.append(
                    _code_execution(
                        part,
                        following
                        if isinstance(following, CodeExecutionResultPart)
                        else None,
                    )
                )
                thought = None

            case ServerToolCallPart():
                tool_use = _server_tool_use(
                    part,
                    next(
                        (
                            later
                            for later in parts[i + 1 :]
                            if isinstance(later, ServerToolResponsePart)
                            and later.id == part.id
                        ),
                        None,
                    ),
                )
                if tool_use is not None:
                    content.append(tool_use)
                    thought = None

            case CodeExecutionResultPart() | ServerToolResponsePart():
                pass  # read with the code or call they answer

            case FunctionResponsePart():
                pass  # a tool message, which callers read

            case NoContentPart():
                if part.thought_signature:
                    sign(part.thought_signature)

    return InspectParts(content, tool_calls)


def server_tool_responses_after_unsigned_calls(parts: list[PartT]) -> list[PartT]:
    """Move each server tool response after the unsigned function calls that follow it.

    Gemini sends a step that runs a server tool (such as search) and calls
    functions in parallel as `[tool_call (signed), function_call (unsigned),
    ..., tool_response (signed)]`. Inspect stores the server tool's call and
    response together in one `ContentToolUse`, so they are rebuilt next to each
    other. Gemini rejects an unsigned function_call placed after the response
    ("Function call is missing a thought_signature") and one given the server
    tool's signature ("Tool type of function_call part does not match with tool
    call context"). This restores the order Gemini sent.

    A run ends at any part other than an unsigned function_call: a signed
    function_call starts a new step, and text, thoughts and other tool parts
    came after the response.
    """
    ordered: list[PartT] = []
    held_responses: list[PartT] = []
    for part in parts:
        match google_part(part):
            case FunctionCallPart(thought_signature=None):
                ordered.append(part)
            case ServerToolResponsePart():
                held_responses.append(part)
            case _:
                ordered.extend(held_responses)
                held_responses.clear()
                ordered.append(part)
    ordered.extend(held_responses)
    return ordered


def media_content(part: InlineMediaPart | FileMediaPart) -> Content | None:
    """The content for a part's media, or None (with a warning) if unsupported."""
    mime_type = part.mime_type.lower()
    if isinstance(part, FileMediaPart):
        if not part.uri:
            logger.warning("file_data without a URI, skipping file content.")
            return None
        if "audio" in mime_type:
            return ContentAudio(
                audio=part.uri, format="wav" if "wav" in mime_type else "mp3"
            )
        if "video" in mime_type:
            return ContentVideo(
                video=part.uri, format=_video_format(mime_type) or "mp4"
            )
        return ContentDocument(
            document=part.uri, mime_type=part.mime_type or "application/octet-stream"
        )

    if not part.data:
        logger.warning(
            f"Received inline_data part with mime_type '{part.mime_type}' but no "
            "data — content dropped (intermittent API issue)."
        )
        return None
    if not mime_type:
        logger.warning("inline_data without a MIME type, skipping inline content.")
        return None
    data_uri = as_data_uri(part.mime_type, base64.b64encode(part.data).decode())
    if mime_type.startswith("image/"):
        return ContentImage(image=data_uri)
    if mime_type.startswith("audio/"):
        if "wav" in mime_type:
            return ContentAudio(audio=data_uri, format="wav")
        if "mp3" in mime_type or "mpeg" in mime_type:
            return ContentAudio(audio=data_uri, format="mp3")
        logger.warning(
            f"Unsupported audio MIME type '{part.mime_type}', skipping audio content."
        )
        return None
    if mime_type.startswith("video/") and (video_format := _video_format(mime_type)):
        return ContentVideo(video=data_uri, format=video_format)
    if mime_type.partition(";")[0].strip() == "application/pdf":
        return ContentDocument(document=data_uri, mime_type="application/pdf")
    logger.warning(
        f"Unsupported inline_data MIME type '{part.mime_type}', "
        "skipping inline content."
    )
    return None


def _video_format(mime_type: str) -> ContentVideoFormat | None:
    if "mpeg" in mime_type:
        return "mpeg"
    if "mov" in mime_type or "quicktime" in mime_type:
        return "mov"
    return "mp4" if "mp4" in mime_type else None


def _tool_call(part: FunctionCallPart, computer_use: bool) -> ToolCall:
    name = part.name or ""
    call_id = part.id or f"{name}_{uuid()}"
    if computer_use and name in GEMINI_COMPUTER_ACTIONS:
        from google.genai.types import FunctionCall

        from inspect_ai.model._providers._google_computer_use import (
            tool_call_from_gemini_computer_action,
        )

        return tool_call_from_gemini_computer_action(
            FunctionCall(name=name, args=part.args), call_id
        )
    return ToolCall(id=call_id, function=name, arguments=part.args)


def _call_anchor(part: FunctionCallPart, call: ToolCall) -> ContentReasoning:
    internal: dict[str, JsonValue] = {
        GEMINI_FUNCTION_CALL_ID_KEY: call.id,
        GEMINI_FUNCTION_KEY: call.function,
    }
    if call.function != part.name:
        # the Inspect call can't tell some computer actions apart (`go_back`,
        # `search`) and drops some of their arguments (`intent`), so the anchor
        # keeps both as sent for replay (`gemini_replay_args`)
        internal[GEMINI_COMPUTER_ACTION_KEY] = part.name
        internal[GEMINI_COMPUTER_ARGS_KEY] = part.args
    return ContentReasoning(
        reasoning=signature_text(part.thought_signature or ""),
        redacted=True,
        internal=internal,
    )


# Server tool calls read as ContentToolUse(tool_type="web_search")
_WEB_SEARCH_TOOL_TYPES = frozenset({"GOOGLE_SEARCH_WEB", "GOOGLE_SEARCH_IMAGE"})


def _code_execution(
    code: ExecutableCodePart, result: CodeExecutionResultPart | None
) -> ContentToolUse:
    failed = (
        result is not None
        and result.outcome is not None
        and result.outcome != "OUTCOME_OK"
    )
    return ContentToolUse(
        tool_type="code_execution",
        id="",
        name=code.language or "LANGUAGE_UNSPECIFIED",
        arguments=code.code,
        result=result.output if result is not None else "",
        error=result.outcome if result is not None and failed else None,
        internal=_replayed_parts(code, result),
    )


def _server_tool_use(
    call: ServerToolCallPart, response: ServerToolResponsePart | None
) -> ContentToolUse | None:
    if call.tool_type not in _WEB_SEARCH_TOOL_TYPES:
        logger.warning(
            f"Skipping unsupported Google server-side tool call type: {call.tool_type!r}."
        )
        return None
    return ContentToolUse(
        tool_type="web_search",
        id=call.id or "",
        name=call.tool_type or "",
        arguments=json.dumps(call.args),
        result=json.dumps(response.response if response is not None else {}),
        internal=_replayed_parts(call, response),
    )


def _replayed_parts(
    call: ExecutableCodePart | ServerToolCallPart,
    result: CodeExecutionResultPart | ServerToolResponsePart | None,
) -> dict[str, JsonValue]:
    """The parts as sent: Gemini 3 needs the signatures they carry on replay."""
    wire: list[JsonValue] = [call.wire]
    if result is not None:
        wire.append(result.wire)
    return {"gemini_parts": wire}


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        found = value.get(to_camel(name))
        return found if found is not None else value.get(name)
    return getattr(value, name, None)


def _object(part: Any, name: str) -> Any:
    value = _field(part, name)
    if (
        value is not None
        and isinstance(part, Mapping)
        and not isinstance(value, Mapping)
    ):
        raise ValueError(
            f"{to_camel(name)}: input should be an object, got {type(value).__name__}"
        )
    return value


def _dict(value: Any, name: str) -> dict[str, Any] | None:
    found = _field(value, name)
    if found is not None and not isinstance(found, dict):
        raise ValueError(
            f"{to_camel(name)}: input should be an object, got {type(found).__name__}"
        )
    return found


def _string(value: Any, name: str) -> str | None:
    found = _field(value, name)
    # the SDK's enums are strings
    found = getattr(found, "value", found)
    if found is not None and not isinstance(found, str):
        raise ValueError(
            f"{to_camel(name)}: input should be a string, got {type(found).__name__}"
        )
    return found


def _wire(
    part: Any, name: str, fields: tuple[str, ...], signature: bytes | str | None
) -> dict[str, JsonValue]:
    """The part's JSON: all of an SDK part, and only the named fields of a client's."""
    if not isinstance(part, Mapping):
        dumped: dict[str, JsonValue] = part.model_dump(
            exclude_none=True, by_alias=True, mode="json"
        )
        return dumped
    payload = _field(part, name)
    values: dict[str, JsonValue] = {}
    for field in fields:
        read = _dict if field in ("args", "response") else _string
        if (value := read(payload, field)) is not None:
            values[to_camel(field)] = value
    wire: dict[str, JsonValue] = {to_camel(name): values}
    if isinstance(signature, bytes):
        wire["thoughtSignature"] = base64.b64encode(signature).decode()
    if _field(part, "thought") is True:
        wire["thought"] = True
    return wire


def _signature(value: Any) -> bytes | str | None:
    if not value:
        return None
    if isinstance(value, bytes):
        return value
    if not isinstance(value, str):
        raise ValueError(
            f"thoughtSignature: input should be a string, got {type(value).__name__}"
        )
    decoded = decode_base64(value)
    return value if decoded is None else decoded


def signature_text(signature: bytes | str) -> str:
    """A signature as `ContentReasoning.reasoning` holds it: standard base64."""
    if isinstance(signature, str):
        return signature
    return base64.b64encode(signature).decode()


def _media_bytes(data: Any) -> bytes:
    if isinstance(data, bytes):
        return data
    if not isinstance(data, str):
        raise ValueError(
            f"inlineData.data: input should be a string, got {type(data).__name__}"
        )
    # some clients wrap base64 in lines
    decoded = decode_base64("".join(data.split()))
    if decoded is None:
        raise ValueError("inlineData.data: input should be base64")
    return decoded


def decode_base64(value: str) -> bytes | None:
    """Decode standard or URL-safe base64, padded or not. None if it is neither.

    The SDK sends bytes as URL-safe base64, and other clients as standard.
    """
    try:
        return base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
    except ValueError:
        return None
