"""Conversion of Gemini `Part`s to Inspect content and tool calls.

`google_part` reads a part once, from the google-genai SDK's `Part` or from the
JSON a Gemini client sends (camelCase or snake_case), into a `GooglePart`.
`parts_to_inspect_content` converts a model turn's parts. The `google`
provider, `messages_from_google()` and the Google agent bridge all use them.

google-genai is an optional dependency, so it is not imported at module level.
"""

import base64
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from itertools import groupby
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
from inspect_ai._util.hash import mm3_hash
from inspect_ai._util.images import as_data_uri
from inspect_ai.model._chat_message import ChatMessage, ChatMessageAssistant
from inspect_ai.model._message_ids import edited_message
from inspect_ai.model._providers._google_computer_use_name import (
    GEMINI_COMPUTER_ACTIONS,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_COMPUTER_ACTION_KEY,
    GEMINI_COMPUTER_ARGS_KEY,
    GEMINI_FUNCTION_CALL_ID_KEY,
    GEMINI_FUNCTION_KEY,
    gemini_anchor_call_id,
)
from inspect_ai.model._reasoning import ReasoningCapsule
from inspect_ai.tool._tool_call import ToolCall

if TYPE_CHECKING:
    from google.genai.types import Content as GoogleContent
    from google.genai.types import Part

logger = getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class _SignedPart:
    thought_signature: bytes | str | None = None
    """The part's signature. A string is not decoded, such as a client's that isn't base64."""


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
    tool_name: str | None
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
    thought = _field(part, "thought") is True
    # Gemini doesn't need the signature of a thought's text or media back
    content_signature = None if thought else signature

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
            tool_name=_string(tool_call, "tool_name"),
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
            thought_signature=content_signature,
            mime_type=_string(blob, "mime_type") or "",
            data=_media_bytes(data) if data is not None else None,
            thought=thought,
        )
    if (file := _object(part, "file_data")) is not None:
        return FileMediaPart(
            thought_signature=signature,
            mime_type=_string(file, "mime_type") or "",
            uri=_string(file, "file_uri") or "",
        )
    text = _string(part, "text")
    if text is not None:
        return TextPart(thought_signature=content_signature, text=text, thought=thought)
    return NoContentPart(thought_signature=content_signature)


_THOUGHT_KEY = "gemini_thought"
_MEDIA_SIGNATURE_KEY = "gemini_media_signature"
_UNSIGNED_MEDIA_KEY = "gemini_unsigned_media"


def is_gemini_thought(content: Content) -> bool:
    """Whether the content is media from a thought, such as a draft image.

    Gemini rejects it as an unsigned image if replay doesn't mark it as a thought.
    """
    return (
        isinstance(content.internal, dict)
        and content.internal.get(_THOUGHT_KEY) is True
    )


def mark_unsigned_finals(turn: Sequence[Content]) -> None:
    """Mark the images of a Gemini turn that are not drafts and have no signature.

    The mark is the image's hash, so an image that replaces it has no mark.
    Without the mark, an image has a signature before it, is a draft, or is in a
    reply that an older version cached, which doesn't say which images are drafts.
    """
    signed = False
    for content in turn:
        if (
            isinstance(content, ContentImage)
            and not signed
            and not is_gemini_thought(content)
        ):
            content.internal = {_UNSIGNED_MEDIA_KEY: _media_hash(content)}
        signed = is_media_signature(content)


def is_unsigned_final(content: Content) -> bool:
    """Whether `mark_unsigned_finals` marked the image, and no edit replaced it."""
    return (
        isinstance(content.internal, dict)
        and _UNSIGNED_MEDIA_KEY in content.internal
        and content.internal[_UNSIGNED_MEDIA_KEY] == _media_hash(content)
    )


_GEMINI_ONLY_KEY = "gemini_only"


def mark_gemini_only(content: Content) -> None:
    """Mark content that `Model` sends only to Gemini."""
    content.internal = {
        **(content.internal if isinstance(content.internal, dict) else {}),
        _GEMINI_ONLY_KEY: True,
    }


def mark_turn_gemini_only(turn: Sequence[Content], *, unsigned_media: bool) -> None:
    """Mark what only Gemini can take back in a turn from a client or the SDK.

    That is its signatures, the content they sign other than text, and its
    server tool uses. Media without a signature is marked if `unsigned_media` or
    if it is from a thought.
    """
    mark_unsigned_finals(turn)
    signs_media = False
    for content in turn:
        match content:
            case ContentText():
                gemini_only = False
            case ContentReasoning():
                gemini_only = content.redacted
            case ContentToolUse():
                gemini_only = True
            case _:
                gemini_only = (
                    unsigned_media or signs_media or is_gemini_thought(content)
                )
        signs_media = is_media_signature(content)
        if gemini_only:
            mark_gemini_only(content)


def is_media_signature(content: Content) -> bool:
    """Whether the content is the signature of the media after it."""
    return (
        isinstance(content, ContentReasoning)
        and isinstance(content.internal, dict)
        and _MEDIA_SIGNATURE_KEY in content.internal
    )


def is_signed_as_sent(content: Content) -> bool:
    """Whether the content takes no signature from the reasoning before it.

    That is a server tool use, which is saved with its own signatures, or an image
    that had none when Inspect read the turn.
    """
    if isinstance(content, ContentToolUse):
        return isinstance(content.internal, dict) and "gemini_parts" in content.internal
    return is_gemini_thought(content) or is_unsigned_final(content)


def is_final_media(content: Content) -> bool:
    """Whether the content is media that can have a signature before it.

    That is media that isn't a draft, and that `mark_unsigned_finals` didn't mark.
    """
    return (
        _media_uri(content) is not None
        and not is_gemini_thought(content)
        and not is_unsigned_final(content)
    )


def place_signatures(turn: Sequence[Content]) -> list[Content]:
    """The turn with each signature directly before the media or text it signs.

    A filter can add, move, replace or remove media. A media signature whose media is
    gone is removed, as it is for no other part. As many identical images as
    signatures keep their order. If an edit changed how many there are, each keeps
    only a signature directly before it.

    A text's signature moves past media that a filter put before the text. It stays
    before media that has no mark in a turn without media signatures, as an older
    version logged a signed image so.
    """
    signatures = {i: c for i, c in enumerate(turn) if is_media_signature(c)}
    signed = {i: _signed_hash(signature) for i, signature in signatures.items()}
    media = {
        i: _media_hash(c)
        for i, c in enumerate(turn)
        if signatures and is_final_media(c)
    }
    identical: dict[str, list[int]] = defaultdict(list)
    for i, media_hash in media.items():
        identical[media_hash].append(i)
    signs: dict[str | None, list[int]] = defaultdict(list)
    for i, signed_hash in signed.items():
        signs[signed_hash].append(i)
    signature_of: dict[int, int] = {}
    for media_hash, same in identical.items():
        if len(same) == len(signs[media_hash]):
            signature_of.update(zip(same, signs[media_hash]))
        else:
            signature_of.update(
                {i: i - 1 for i in same if signed.get(i - 1) == media_hash}
            )
    placed: list[Content] = []
    for i, content in enumerate(turn):
        if i in signature_of:
            placed.append(turn[signature_of[i]])
        if i not in signatures:
            placed.append(content)

    def passes(content: Content) -> bool:
        return is_media_signature(content) or (
            _media_uri(content) is not None
            and (bool(signatures) or not is_final_media(content))
        )

    for i, content in enumerate(placed):
        if (
            isinstance(content, ContentReasoning)
            and content.redacted
            and not is_media_signature(content)
            and gemini_anchor_call_id(content) is None
        ):
            end = i + 1
            while end < len(placed) and passes(placed[end]):
                end += 1
            if end < len(placed) and isinstance(placed[end], ContentText):
                placed[i:end] = [*placed[i + 1 : end], content]
    return placed


def _signed_hash(signature: Content) -> str | None:
    """The hash of the media that the signature names, or None if it isn't one now."""
    assert isinstance(signature, ContentReasoning)
    assert isinstance(signature.internal, dict)
    if not signature.reasoning or not signature.redacted:
        return None
    signed = signature.internal[_MEDIA_SIGNATURE_KEY]
    return signed if isinstance(signed, str) else None


def _media_hash(media: Content) -> str:
    return mm3_hash(_media_uri(media) or "")


def _media_uri(content: Content) -> str | None:
    match content:
        case ContentImage():
            return content.image
        case ContentAudio():
            return content.audio
        case ContentVideo():
            return content.video
        case ContentDocument():
            return content.document
        case _:
            return None


def is_reasoning(content: Content) -> bool:
    """Whether the content is reasoning, which a draft image from a thought is too."""
    return isinstance(content, ContentReasoning) or is_gemini_thought(content)


def is_call_position(content: Content) -> bool:
    """Whether the content only marks where Gemini made an unsigned call."""
    return (
        isinstance(content, ContentReasoning)
        and gemini_anchor_call_id(content) is not None
        and not content.reasoning
    )


def without_reasoning(turn: Sequence[Content]) -> list[Content]:
    """The turn without its reasoning, except what Gemini needs back.

    That is the signature and place of a function call with an anchor, and every
    signature in a turn with an image or audio that Gemini signed. Without them,
    Gemini rejects the turn.
    """
    signed_media = any(map(is_media_signature, turn)) and any(map(is_final_media, turn))
    kept: list[Content] = []
    for content in turn:
        if not is_reasoning(content):
            kept.append(content)
        elif not isinstance(content, ContentReasoning):
            continue
        elif gemini_anchor_call_id(content) is not None or (
            signed_media and content.redacted
        ):
            signature = content.reasoning if content.redacted else ""
            kept.append(
                content.model_copy(
                    update={"reasoning": signature, "redacted": True, "summary": None}
                )
            )
    return kept


def is_gemini_only(content: Content | ReasoningCapsule) -> bool:
    return isinstance(content.internal, dict) and _GEMINI_ONLY_KEY in content.internal


def without_gemini_only_content(messages: list[ChatMessage]) -> list[ChatMessage]:
    """The messages without the content that `mark_gemini_only` marked.

    Other providers reject much of it, such as signatures and server tool calls.
    They get the thought that a signature has as its summary, and no turn that
    has nothing left.
    """
    kept: list[ChatMessage] = []
    for message in messages:
        if isinstance(message, ChatMessageAssistant) and isinstance(
            message.content, list
        ):
            content: list[Content] = []
            for c in message.content:
                if not is_gemini_only(c):
                    content.append(c)
                elif isinstance(c, ContentReasoning) and c.summary:
                    content.append(ContentReasoning(reasoning=c.summary))
            if any(is_gemini_only(c) for c in message.content):
                if not content and not message.tool_calls:
                    continue
                message = edited_message(message, content=content or "")
        kept.append(message)
    return kept


GoogleContentT = TypeVar("GoogleContentT", "GoogleContent", dict[str, Any])


def join_streamed_turns(contents: Sequence[GoogleContentT]) -> list[GoogleContentT]:
    """Contents with a turn that has to stay whole as one model content.

    The SDK's `Chat.send_message_stream()` records each chunk of a turn as a
    model content. A server tool result can then be in a later one than its
    call, and an image Gemini signed in another than the turn's other
    signatures, which Gemini requires with it. The contents of such a turn
    become one, as when it isn't streamed, and so do the pieces of each text.
    Others are unchanged.
    """
    joined: list[GoogleContentT] = []
    for is_model_turn, group in groupby(contents, _is_model_content):
        chunks = list(group)
        if is_model_turn and (
            any(
                _has_part(chunk, "tool_response", "code_execution_result")
                for chunk in chunks[1:]
            )
            or (len(chunks) > 1 and any(map(_has_signed_media, chunks)))
        ):
            parts = _join_text([part for chunk in chunks for part in _parts(chunk)])
            first = chunks[0]
            chunks = [
                {**first, "parts": parts}
                if isinstance(first, dict)
                else first.model_copy(update={"parts": parts})
            ]
        joined.extend(chunks)
    return joined


def _join_text(parts: list[Any]) -> list[Any]:
    """Parts with the consecutive pieces of a text or thought as one part.

    A signature ends the text it comes with, or directly after.
    """
    runs: list[list[Any]] = []
    for part in parts:
        if (
            runs
            and _is_text(runs[-1][-1])
            and _is_text(part)
            and _field(runs[-1][-1], "thought_signature") is None
            and bool(_field(runs[-1][-1], "thought")) == bool(_field(part, "thought"))
        ):
            runs[-1].append(part)
        else:
            runs.append([part])
    joined: list[Any] = []
    for run in runs:
        last = run[-1]
        if len(run) > 1:
            text = "".join(_field(part, "text") or "" for part in run)
            last = (
                {**last, "text": text}
                if isinstance(last, dict)
                else last.model_copy(update={"text": text})
            )
        joined.append(last)
    return joined


def _is_text(part: Any) -> bool:
    """Whether a part's content is text, or only a signature."""
    fields = part if isinstance(part, dict) else getattr(part, "__dict__", None)
    if fields is None or not isinstance(_field(part, "text"), str | None):
        return False
    return {name for name, value in fields.items() if value is not None} <= {
        "text",
        "thought",
        "thought_signature",
        "thoughtSignature",
        "part_metadata",
        "partMetadata",
    }


def _is_model_content(content: "GoogleContent | dict[str, Any]") -> bool:
    # some clients send function results as the model
    return _field(content, "role") == "model" and not _has_part(
        content, "function_response"
    )


def _parts(content: "GoogleContent | dict[str, Any]") -> list[Any]:
    return list(_field(content, "parts") or [])


def _has_part(content: "GoogleContent | dict[str, Any]", *names: str) -> bool:
    return any(
        _field(part, name) is not None for part in _parts(content) for name in names
    )


def _has_signed_media(content: "GoogleContent | dict[str, Any]") -> bool:
    return any(
        _field(part, "inline_data") is not None
        and _field(part, "thought_signature") is not None
        for part in _parts(content)
    )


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
    with, where replay reads it. When it follows a thought, that reasoning has
    the signature and keeps the thought as its `summary`.

    Every function call has such a reasoning anchor, which names the call. One
    without a signature marks only the call's position: Gemini takes an
    unsigned call where the model made it and rejects it elsewhere, or with
    another part's signature.

    Args:
        parts: The turn's parts.
        allow_file_data: Convert `file_data` references without a signature.
            Inspect can't replay a reference, so others are skipped with a warning.
        computer_use: Read Gemini computer actions as calls to `computer`.
    """
    content: list[Content] = []
    tool_calls: list[ToolCall] = []
    results = server_tool_results(parts)
    answers = set(results.values())
    # the last thought, while a signature that arrives next is its own
    thought: ContentReasoning | None = None

    def sign(signature: bytes | str) -> ContentReasoning:
        nonlocal thought
        if thought is None:
            signed = ContentReasoning(reasoning="")
            content.append(signed)
        else:
            signed = thought
            signed.summary = signed.reasoning
        signed.reasoning = signature_text(signature)
        signed.redacted = True
        thought = None
        return signed

    for i, part in enumerate(parts):
        match part:
            case TextPart(thought=True):
                thought = ContentReasoning(reasoning=part.text)
                content.append(thought)

            case TextPart():
                if part.thought_signature:
                    sign(part.thought_signature)
                content.append(ContentText(text=part.text))
                thought = None

            case InlineMediaPart() | FileMediaPart():
                if isinstance(part, FileMediaPart) and not allow_file_data:
                    logger.warning("Skipping file_data content in a Gemini response.")
                elif isinstance(part, FileMediaPart) and part.thought_signature:
                    logger.warning("Skipping a signed file_data reference.")
                elif (media := media_content(part)) is not None:
                    if part.thought_signature:
                        # Gemini rejects its image without it, so compaction keeps it
                        signed = sign(part.thought_signature)
                        # names what it signs, for `place_signatures`
                        signed.internal = {_MEDIA_SIGNATURE_KEY: _media_hash(media)}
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
                result = parts[results[i]] if i in results else None
                assert result is None or isinstance(result, CodeExecutionResultPart)
                content.append(_code_execution(part, result))
                thought = None

            case ServerToolCallPart():
                response = parts[results[i]] if i in results else None
                assert response is None or isinstance(response, ServerToolResponsePart)
                tool_use = _server_tool_use(part, response)
                if tool_use is not None:
                    content.append(tool_use)
                    thought = None

            case CodeExecutionResultPart() | ServerToolResponsePart():
                # the others are read with the code or call they answer
                if i not in answers:
                    logger.warning(
                        "Skipping a Gemini server tool result that isn't with its call."
                    )

            case FunctionResponsePart():
                pass  # a tool message, which callers read

            case NoContentPart():
                if part.thought_signature:
                    sign(part.thought_signature)

    return InspectParts(content, tool_calls)


def server_tool_results(parts: Sequence[GooglePart]) -> dict[int, int]:
    """The index of each server tool result Inspect keeps, by the index of its call.

    A server tool call has the first response after it with its id.

    A code execution result is kept only directly after its code. When Gemini
    runs code beside other calls, the results come after all of them. Replay
    sends each result next to its code, and Gemini then rejects the unsigned
    calls that follow ("Function call is missing a thought_signature"). It
    accepts the code without its result, but can give an empty reply.

    Code and a result with the same id go together. Any other result can be
    another code's if the code or the result has no id. It is kept only if no
    later one can be this code's. Earlier code without a result doesn't matter:
    a client sends that back when Inspect left the result out.
    """
    results: dict[int, int] = {}
    # by id, the first response after the part at `i`
    responses: dict[str | None, int] = {}
    code_ids: set[str | None] = set()
    # the ids of code with a result after it that has the same id
    paired: set[str | None] = set()
    for part in parts:
        if isinstance(part, ExecutableCodePart) and part.id:
            code_ids.add(part.id)
        elif isinstance(part, CodeExecutionResultPart) and part.id in code_ids:
            paired.add(part.id)
    # the results after `i`, with and without an id, that name no code and that no
    # code after `i` accounts for
    named = unnamed = 0
    for i in reversed(range(len(parts))):
        part = parts[i]
        if isinstance(part, ServerToolResponsePart):
            responses[part.id] = i
        elif isinstance(part, ServerToolCallPart) and part.id in responses:
            results[i] = responses[part.id]
        elif isinstance(part, CodeExecutionResultPart) and part.id not in code_ids:
            if part.id:
                named += 1
            else:
                unnamed += 1
        elif isinstance(part, ExecutableCodePart):
            result = parts[i + 1] if i + 1 < len(parts) else None
            # a result with an id can only be from code with that id or without one
            possible = unnamed if part.id else named + unnamed
            if isinstance(result, CodeExecutionResultPart) and (
                result.id == part.id
                if part.id in paired or (part.id and result.id)
                else possible == 1 and result.id not in code_ids
            ):
                results[i] = i + 1
            if part.id in paired:
                continue
            if named and not part.id:
                named -= 1
            elif unnamed:
                unnamed -= 1
    return results


def media_content(part: InlineMediaPart | FileMediaPart) -> Content | None:
    """The content for a part's media, or None (with a warning) if unsupported."""
    mime_type = part.mime_type
    if isinstance(part, FileMediaPart):
        if not part.uri:
            logger.warning("file_data without a URI, skipping file content.")
            return None
        if "audio" in mime_type:
            return ContentAudio(
                audio=part.uri, format="wav" if "wav" in mime_type else "mp3"
            )
        if "video" in mime_type:
            return ContentVideo(video=part.uri, format=_video_format(mime_type))
        return ContentDocument(
            document=part.uri, mime_type=mime_type or "application/octet-stream"
        )

    if not part.data:
        logger.warning(
            f"Received inline_data part with mime_type '{mime_type}' but no "
            "data — content dropped (intermittent API issue)."
        )
        return None
    if not mime_type:
        logger.warning("inline_data without a MIME type, skipping inline content.")
        return None
    data_uri = as_data_uri(mime_type, base64.b64encode(part.data).decode())
    if mime_type.startswith("image/"):
        return ContentImage(image=data_uri)
    if mime_type.startswith("audio/"):
        if "wav" in mime_type:
            return ContentAudio(audio=data_uri, format="wav")
        if "mp3" in mime_type or "mpeg" in mime_type:
            return ContentAudio(audio=data_uri, format="mp3")
        logger.warning(
            f"Unsupported audio MIME type '{mime_type}', skipping audio content."
        )
        return None
    logger.warning(
        f"Unsupported inline_data MIME type '{mime_type}', skipping inline content."
    )
    return None


def _video_format(mime_type: str) -> ContentVideoFormat:
    if "mpeg" in mime_type:
        return "mpeg"
    return "mov" if "mov" in mime_type or "quicktime" in mime_type else "mp4"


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
    wires: list[JsonValue] = [call.wire] if result is None else [call.wire, result.wire]
    return {"gemini_parts": wires}


def server_tool_parts(tool: ContentToolUse) -> list[dict[str, Any]] | None:
    """The JSON of the parts Gemini sent for a server tool use, or None if not saved.

    They have the arguments and result that `tool` has now, which a filter or
    compaction can change. Text that isn't a JSON object goes in one.
    """
    if not isinstance(tool.internal, dict) or not isinstance(
        saved := tool.internal.get("gemini_parts"), list
    ):
        return None
    parts = [deepcopy(part) for part in saved if isinstance(part, dict)]
    for part in parts:
        for name, payload in part.items():
            if not isinstance(payload, dict):
                continue
            match _camel(name):
                case "toolCall":
                    if tool.arguments != json.dumps(payload.get("args") or {}):
                        args = _json_object(tool.arguments)
                        payload["args"] = (
                            {"arguments": tool.arguments} if args is None else args
                        )
                case "toolResponse":
                    if tool.result != json.dumps(payload.get("response")):
                        response = _json_object(tool.result)
                        payload["response"] = (
                            {"result": tool.result} if response is None else response
                        )
                case "executableCode":
                    if tool.arguments != (payload.get("code") or ""):
                        payload["code"] = tool.arguments
                case "codeExecutionResult":
                    if tool.result != (payload.get("output") or ""):
                        payload["output"] = tool.result
    return parts


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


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
        wire["thoughtSignature"] = signature_text(signature)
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
