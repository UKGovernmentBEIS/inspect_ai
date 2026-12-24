"""Conversion of Gemini `Part`s to Inspect content and tool calls.

`google_part` reads a part once, from the google-genai SDK's `Part` or from the
JSON a Gemini client sends (camelCase or snake_case), into a `GooglePart`.
`parts_to_inspect_content` converts a model turn's parts. The `google`
provider, `messages_from_google()` and the Google agent bridge all use them.

google-genai is an optional dependency, so it is not imported at module level.
"""

import base64
import json
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from itertools import islice
from logging import getLogger
from math import isfinite
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias, TypeVar

from pydantic import JsonValue, ValidationError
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
    video_metadata: dict[str, JsonValue] | None = None
    """The clip and sampling rate of a video, as `VideoMetadata` JSON."""


@dataclass(frozen=True, kw_only=True)
class FileMediaPart(_SignedPart):
    mime_type: str
    uri: str
    video_metadata: dict[str, JsonValue] | None = None
    """The clip and sampling rate of a video, as `VideoMetadata` JSON."""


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
    id: str | None
    language: str | None
    code: str
    wire: dict[str, JsonValue]
    """The part's JSON, which replay sends back."""


@dataclass(frozen=True, kw_only=True)
class CodeExecutionResultPart(_SignedPart):
    id: str | None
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
    tool_type: str | None
    response: dict[str, Any] | None
    wire: dict[str, JsonValue]
    """The part's JSON, which replay sends back."""


@dataclass(frozen=True, kw_only=True)
class NoContentPart(_SignedPart):
    """A part with only a signature, or with nothing Inspect reads."""


@dataclass(frozen=True, kw_only=True)
class EmbeddedReasoningPart(_SignedPart):
    """Reasoning the agent bridge put in a turn's text, where it was."""

    reasoning: ContentReasoning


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
    | EmbeddedReasoningPart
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
            tool_type=_string(tool_response, "tool_type"),
            response=_dict(tool_response, "response"),
            wire=_wire(
                part, "tool_response", ("id", "tool_type", "response"), signature
            ),
        )
    if (code := _object(part, "executable_code")) is not None:
        return ExecutableCodePart(
            thought_signature=signature,
            id=_string(code, "id"),
            language=_string(code, "language"),
            code=_string(code, "code") or "",
            wire=_wire(part, "executable_code", ("id", "language", "code"), signature),
        )
    if (result := _object(part, "code_execution_result")) is not None:
        return CodeExecutionResultPart(
            thought_signature=signature,
            id=_string(result, "id"),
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
            video_metadata=_video_metadata(part),
        )
    if (file := _object(part, "file_data")) is not None:
        return FileMediaPart(
            thought_signature=signature,
            mime_type=_string(file, "mime_type") or "",
            uri=_string(file, "file_uri") or "",
            video_metadata=_video_metadata(part),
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


def is_thought_media(content: Content | None) -> bool:
    """Whether the content is media in a thought, which has the signature before it."""
    return (
        content is not None
        and not isinstance(content, ContentReasoning)
        and is_gemini_thought(content)
    )


_VIDEO_METADATA_KEY = "gemini_video_metadata"


def gemini_video_metadata(content: Content) -> dict[str, JsonValue] | None:
    """The clip and sampling rate a Gemini client set for a video, if any.

    `VideoMetadata` JSON, which `ContentVideo` has no field for. Only the
    `google` provider sends it, so `Model` refuses it for any other
    (`VideoMetadataNotSupported`).
    """
    if isinstance(content, ContentVideo) and isinstance(content.internal, dict):
        metadata = content.internal.get(_VIDEO_METADATA_KEY)
        if isinstance(metadata, dict):
            return metadata
    return None


class VideoMetadataNotSupported(ValueError):
    """A model that isn't Google's was sent a video with `gemini_video_metadata`."""

    # the agent bridge gives its client this status
    status_code = 400

    def __init__(self, model: str) -> None:
        super().__init__(
            "videoMetadata: only a Google model takes a video's clip or frame rate, "
            f"and '{model}' would get the whole video"
        )


def unsupported_media_selection(part: Any) -> str | None:
    """The field of a part that selects some of an audio or document file, if any.

    Inspect has nowhere to keep it, so the model would get the whole file.
    """
    for name in ("audio_metadata", "document_metadata"):
        if _field(part, name) is not None:
            return to_camel(name)
    return None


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

    Raises:
        ValueError: If a server tool result can answer more than one call.
    """
    content: list[Content] = []
    tool_calls: list[ToolCall] = []
    results = _server_tool_results(parts)
    answers = set(results.values())
    # a call says where it was only if that places a result
    placed = any(result != call + 1 for call, result in results.items())

    def positions(call: int) -> list[JsonValue]:
        return [call, results[call]] if call in results else [call]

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
                        media.internal = {
                            **(
                                media.internal
                                if isinstance(media.internal, dict)
                                else {}
                            ),
                            _THOUGHT_KEY: True,
                        }
                    content.append(media)
                    thought = None

            case FunctionCallPart():
                if part.name is None:
                    continue
                call = _tool_call(part, computer_use)
                content.append(_call_anchor(part, call, i if placed else None))
                tool_calls.append(call)
                thought = None

            case ExecutableCodePart():
                result = parts[results[i]] if i in results else None
                assert result is None or isinstance(result, CodeExecutionResultPart)
                content.append(_code_execution(part, result, positions(i)))
                thought = None

            case ServerToolCallPart():
                response = parts[results[i]] if i in results else None
                assert response is None or isinstance(response, ServerToolResponsePart)
                tool_use = _server_tool_use(part, response, positions(i))
                if tool_use is not None:
                    content.append(tool_use)
                    thought = None

            case EmbeddedReasoningPart():
                content.append(part.reasoning)
                thought = None

            case CodeExecutionResultPart() | ServerToolResponsePart():
                # the others are read with the code or call they answer
                if i not in answers:
                    logger.warning(
                        "Skipping a Gemini server tool result without its call."
                    )

            case FunctionResponsePart():
                pass  # a tool message, which callers read

            case NoContentPart():
                if part.thought_signature:
                    sign(part.thought_signature)

    return InspectParts(content, tool_calls)


_CallKind = tuple[type[GooglePart], str | None]
"""The type of a call part, and the tool type of a server tool call."""


def _server_tool_results(parts: Sequence[GooglePart]) -> dict[int, int]:
    """The index of each server tool result in a turn, by the index of its call.

    A result answers one call, and a call has one result. They match by id. If
    either has no id, a code execution result answers the code directly before
    it, and any result answers the only call of its kind that is waiting for one.
    A result with no call that fits it isn't in the return value.

    Raises:
        ValueError: If a result can answer more than one call.
    """
    results: dict[int, int] = {}

    by_id: dict[tuple[bool, str], deque[int]] = {}
    for i, part in enumerate(parts):
        if isinstance(part, ExecutableCodePart | ServerToolCallPart) and part.id:
            key = (isinstance(part, ExecutableCodePart), part.id)
            by_id.setdefault(key, deque()).append(i)
        elif isinstance(part, CodeExecutionResultPart | ServerToolResponsePart):
            key = (isinstance(part, CodeExecutionResultPart), part.id or "")
            if part.id and (called := by_id.get(key)):
                results[called.popleft()] = i
    matched = {*results, *results.values()}

    # the other calls waiting for a result, with no id and with one
    unnamed: dict[_CallKind, list[int]] = {}
    named: dict[_CallKind, list[int]] = {}
    # code before this was passed over by a result that it could have had
    passed_over = -1
    previous = -1
    for i, part in enumerate(parts):
        if i in matched:
            pass
        elif isinstance(part, ExecutableCodePart | ServerToolCallPart):
            tool_type = part.tool_type if isinstance(part, ServerToolCallPart) else None
            waiting = named if part.id else unnamed
            waiting.setdefault((type(part), tool_type), []).append(i)
        elif isinstance(part, CodeExecutionResultPart | ServerToolResponsePart):
            # two different ids don't match
            fitting = (unnamed,) if part.id else (unnamed, named)
            # two are enough to say that there is more than one
            fits = list(islice(_waiting_calls(fitting, part), 2))
            is_code = isinstance(part, CodeExecutionResultPart)
            adjacent = [c for c in fitting if previous in c.get(_CODE, ())[-1:]]
            if is_code and adjacent:
                results[previous] = i
                adjacent[0][_CODE].pop()
                if len(fits) > 1:
                    passed_over = previous
            elif len(fits) == 1 and not (is_code and fits[0][2] < passed_over):
                [(calls, kind, call)] = fits
                results[call] = i
                del calls[kind]
            elif fits:
                name = "codeExecutionResult" if is_code else "toolResponse"
                raise ValueError(f"{name}: can answer more than one call")
        previous = i
    return results


_CODE: _CallKind = (ExecutableCodePart, None)


def _waiting_calls(
    waiting: Sequence[dict[_CallKind, list[int]]],
    result: CodeExecutionResultPart | ServerToolResponsePart,
) -> Iterator[tuple[dict[_CallKind, list[int]], _CallKind, int]]:
    """The waiting calls that are of the result's kind, each with where it waits.

    A server tool response without a type fits a call of any type.
    """
    for calls in waiting:
        kinds: Iterable[_CallKind]
        if isinstance(result, CodeExecutionResultPart):
            kinds = (_CODE,)
        elif result.tool_type is None:
            kinds = (kind for kind in calls if kind != _CODE)
        else:
            kinds = ((ServerToolCallPart, result.tool_type),)
        for kind in kinds:
            for call in calls.get(kind, ()):
                yield calls, kind, call


_SERVER_TOOL_FIELDS = (
    "executable_code",
    "code_execution_result",
    "tool_call",
    "tool_response",
)


def join_split_server_tools(
    contents: Sequence[tuple[str | None, list[PartT]]],
) -> list[tuple[str | None, list[PartT]]]:
    """Join the contents of a model turn that split a server tool call from its result.

    `Chat.send_message_stream()` records each chunk of a turn as its own
    `Content`. Those from a call's to its result's become one, which
    `parts_to_inspect_content` reads as if the turn had not been split.

    Args:
        contents: The role and parts of each content.

    Raises:
        ValueError: If a result can answer more than one call, or a server tool
            part is malformed (`google_part`).
    """
    # the last content to join to a content, by index
    join_to: dict[int, int] = {}
    # the turn's parts, read only if they are a server tool's, and their contents
    turn: list[GooglePart] = []
    turn_contents: list[int] = []

    def end_turn() -> None:
        for call, result in _server_tool_results(turn).items():
            first, last = turn_contents[call], turn_contents[result]
            join_to[first] = max(last, join_to.get(first, last))
        turn.clear()
        turn_contents.clear()

    for i, (role, parts) in enumerate(contents):
        # a function's result, which some clients send in a model turn, ends it
        if role != "model" or any(
            _field(part, "function_response") is not None for part in parts
        ):
            end_turn()
        if role == "model":
            for part in parts:
                is_server_tool = any(
                    _field(part, name) is not None for name in _SERVER_TOOL_FIELDS
                )
                turn.append(google_part(part) if is_server_tool else NoContentPart())
                turn_contents.append(i)
    end_turn()

    joined: list[tuple[str | None, list[PartT]]] = []
    last = -1
    for i, (role, parts) in enumerate(contents):
        if i <= last:
            joined[-1][1].extend(parts)
        else:
            joined.append((role, list(parts)))
        last = max(last, join_to.get(i, i))
    return joined


def server_tool_results_as_sent(
    parts: list[PartT],
    sources: Sequence[tuple[ContentReasoning | ContentToolUse, list[PartT]]],
) -> list[PartT]:
    """Put each server tool result where it was among the turn's calls and results.

    Gemini can send other calls between a server tool call and its result, as in
    `[tool_call (signed), function_call (unsigned), tool_response (signed)]`.
    Inspect stores the call and result together in one `ContentToolUse`, so they
    are rebuilt next to each other. Gemini rejects the unsigned function_call
    after the response ("Function call is missing a thought_signature") and one
    given the server tool's signature ("Tool type of function_call part does not
    match with tool call context").

    A result goes after the last call that was before it, so one that a filter
    removed doesn't move it. A tool use from a log older than `_POSITIONS_KEY`
    doesn't say where its result was. A search's goes after the unsigned
    function calls that follow it.

    Args:
        parts: The turn's parts, each result directly after its call.
        sources: Each server tool use and function call anchor, with its own
            items of `parts`.
    """
    positions = {
        id(part): position
        for source, own in sources
        if isinstance(source.internal, dict)
        and isinstance(stored := source.internal.get(_POSITIONS_KEY), list)
        for part, position in zip(own, stored)
        if isinstance(position, int)
    }
    read = [google_part(part) for part in parts]
    # the number of unsigned function calls from each part on
    unsigned = [0] * (len(parts) + 1)
    for i in range(len(parts) - 1, -1, -1):
        part = read[i]
        if isinstance(part, FunctionCallPart) and part.thought_signature is None:
            unsigned[i] = unsigned[i + 1] + 1

    # the results that go after each part
    after: dict[int, list[PartT]] = {}
    # the position and index of each call and result of a turn
    turn: list[tuple[int, int]] = []

    def end_turn() -> None:
        last = -1
        for _, i in sorted(turn):
            if isinstance(read[i], _RESULT_PARTS):
                after.setdefault(last, []).append(parts[i])
            else:
                last = i
        turn.clear()

    last_position = -1
    for i, part in enumerate(read):
        position = positions.get(id(parts[i]))
        if isinstance(part, _RESULT_PARTS):
            if position is not None:
                turn.append((position, i))
            else:
                is_search = isinstance(part, ServerToolResponsePart)
                last = i + (unsigned[i + 1] if is_search else 0)
                after.setdefault(last, []).append(parts[i])
        elif position is not None:
            # turns can be joined in one message, and each has its own positions
            if position <= last_position:
                end_turn()
            turn.append((position, i))
            last_position = position
    end_turn()

    ordered: list[PartT] = []
    for i, part in enumerate(read):
        if not isinstance(part, _RESULT_PARTS):
            ordered.append(parts[i])
        ordered.extend(after.get(i, ()))
    return ordered


_RESULT_PARTS = (CodeExecutionResultPart, ServerToolResponsePart)


def media_content(part: InlineMediaPart | FileMediaPart) -> Content | None:
    """The content for a part's media, or None (with a warning) if unsupported."""
    mime_type = part.mime_type.lower()
    if part.video_metadata and "video" not in mime_type:
        logger.warning(f"Ignoring videoMetadata on '{part.mime_type}' content.")
    if isinstance(part, FileMediaPart):
        if not part.uri:
            logger.warning("file_data without a URI, skipping file content.")
            return None
        if "audio" in mime_type:
            return ContentAudio(
                audio=part.uri, format="wav" if "wav" in mime_type else "mp3"
            )
        if "video" in mime_type:
            return _video(part.uri, _video_format(mime_type) or "mp4", part)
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
        return _video(data_uri, video_format, part)
    if mime_type.partition(";")[0].strip() == "application/pdf":
        return ContentDocument(document=data_uri, mime_type="application/pdf")
    logger.warning(
        f"Unsupported inline_data MIME type '{part.mime_type}', "
        "skipping inline content."
    )
    return None


def _video(
    video: str, format: ContentVideoFormat, part: InlineMediaPart | FileMediaPart
) -> ContentVideo:
    metadata = part.video_metadata
    return ContentVideo(
        video=video,
        format=format,
        internal={_VIDEO_METADATA_KEY: metadata} if metadata else None,
    )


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


def _call_anchor(
    part: FunctionCallPart, call: ToolCall, position: int | None
) -> ContentReasoning:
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
    if position is not None:
        internal[_POSITIONS_KEY] = [position]
    return ContentReasoning(
        reasoning=signature_text(part.thought_signature or ""),
        redacted=True,
        internal=internal,
    )


# Server tool calls read as ContentToolUse(tool_type="web_search")
_WEB_SEARCH_TOOL_TYPES = frozenset({"GOOGLE_SEARCH_WEB", "GOOGLE_SEARCH_IMAGE"})


def _code_execution(
    code: ExecutableCodePart,
    result: CodeExecutionResultPart | None,
    positions: list[JsonValue],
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
        internal=_replayed_parts(code, result, positions),
    )


def _server_tool_use(
    call: ServerToolCallPart,
    response: ServerToolResponsePart | None,
    positions: list[JsonValue],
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
        internal=_replayed_parts(call, response, positions),
    )


_POSITIONS_KEY = "gemini_positions"
"""Where a call, and a server tool's result, were among the turn's parts."""


def _replayed_parts(
    call: ExecutableCodePart | ServerToolCallPart,
    result: CodeExecutionResultPart | ServerToolResponsePart | None,
    positions: list[JsonValue],
) -> dict[str, JsonValue]:
    """The parts as sent: Gemini 3 needs the signatures they carry on replay."""
    wires: list[JsonValue] = [call.wire] if result is None else [call.wire, result.wire]
    return {"gemini_parts": wires, _POSITIONS_KEY: positions}


# called for every field of every part of a history
_camel = cache(to_camel)


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        found = value.get(_camel(name))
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


def _video_metadata(part: Any) -> dict[str, JsonValue] | None:
    value = _field(part, "video_metadata")
    if value is None:
        return None
    from google.genai.types import VideoMetadata

    try:
        metadata = VideoMetadata.model_validate(value)
    except ValidationError as ex:
        raise ValueError(f"videoMetadata: {ex.errors()[0]['msg']}") from ex
    except AttributeError as ex:
        # the SDK's enums raise it for a value that isn't a string
        raise ValueError("videoMetadata: contentLayers should be strings") from ex
    if metadata.fps is not None and not isfinite(metadata.fps):
        raise ValueError("videoMetadata: fps should be a finite number")
    dumped: dict[str, JsonValue] = metadata.model_dump(
        exclude_none=True, by_alias=True, mode="json"
    )
    return dumped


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
