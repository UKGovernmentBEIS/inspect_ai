"""Conversion functions for Google GenAI models."""

import json
from logging import getLogger
from typing import TYPE_CHECKING, Any, Sequence, Union

from pydantic_core import to_jsonable_python
from shortuuid import uuid

from inspect_ai._util.content import (
    Content as InspectContent,
)
from inspect_ai._util.content import ContentReasoning, ContentToolUse
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._google_parts import (
    FileMediaPart,
    FunctionResponsePart,
    GooglePart,
    InlineMediaPart,
    InspectParts,
    TextPart,
    google_part,
    join_split_server_tools,
    parts_to_inspect_content,
    unsupported_media_selection,
)
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers._google_reasoning import gemini_anchor_call_id
from inspect_ai.model._providers.providers import validate_google_client
from inspect_ai.tool import ToolCallError

if TYPE_CHECKING:
    from google.genai.types import Content, ContentDict, GenerateContentResponse, Part

logger = getLogger(__name__)


async def messages_from_google(
    contents: "Sequence[Content | ContentDict]",
    system_instruction: str | None = None,
    model: str | None = None,
) -> list[ChatMessage]:
    """Convert Google GenAI Content list into Inspect messages.

    Args:
        contents: Google GenAI Content objects or dicts that can be converted.
        system_instruction: Optional system instruction string.
        model: Optional model name to tag assistant messages with.

    Returns:
        List of Inspect ChatMessage objects.

    Raises:
        ValueError: If a server tool result can answer more than one call.
    """
    validate_google_client("messages_from_google()")

    from google.genai.types import Content

    messages: list[ChatMessage] = []

    # Add system instruction as first message if provided
    if system_instruction:
        messages.append(ChatMessageSystem(content=system_instruction))

    # Convert dicts to Content if needed
    read = [
        Content.model_validate(content) if isinstance(content, dict) else content
        for content in contents
    ]
    joined = join_split_server_tools(
        [(content.role, content.parts or []) for content in read]
    )

    # Convert each Content to ChatMessage (may produce multiple messages per Content)
    for role, parts in joined:
        content = Content(role=role, parts=parts)
        message_list = await chat_message_from_google_content(content, model)
        messages.extend(message_list)  # Flatten: extend instead of append

    return messages


async def model_output_from_google(
    response: Union["GenerateContentResponse", dict[str, Any]],
    model: str | None = None,
) -> ModelOutput:
    """Convert Google GenerateContentResponse into Inspect ModelOutput.

    Args:
        response: Google GenerateContentResponse object or dict that can be converted.
        model: Optional model name override.

    Returns:
        Inspect ModelOutput object.

    Raises:
        ValidationError: If the dict can't be converted into a GenerateContentResponse.
        ValueError: If a server tool result can answer more than one call.
    """
    validate_google_client("model_output_from_google()")

    from google.genai.types import GenerateContentResponse

    from inspect_ai.model._providers.google import (
        completion_choices_from_candidates,
        usage_metadata_to_model_usage,
    )

    # Convert dict to GenerateContentResponse if needed
    if isinstance(response, dict):
        response = GenerateContentResponse.model_validate(response)

    # Determine model name
    model_name = model or response.model_version or "unknown"

    # Create ModelOutput
    return ModelOutput(
        model=model_name,
        choices=completion_choices_from_candidates(model_name, response),
        usage=usage_metadata_to_model_usage(response.usage_metadata),
        response_id=response.response_id,
    )


async def chat_message_from_google_content(
    content: "Content", model: str | None = None
) -> list[ChatMessage]:
    """Convert a single Google Content to ChatMessage list.

    A single Content may produce multiple messages if it contains mixed
    user text and function responses.

    Args:
        content: Google GenAI Content object.
        model: Optional model name for assistant messages.

    Returns:
        List of ChatMessage objects (typically one, but can be multiple for mixed content).
    """
    if content.role == "model":
        # Assistant message
        message_content, tool_calls = _model_turn(content.parts or [])

        return [
            ChatMessageAssistant(
                content=message_content if message_content else "",
                tool_calls=tool_calls if tool_calls else None,
                model=model,
                source="generate",
            )
        ]
    elif content.role == "tool":
        # Official SDK pattern: separate Content with role='tool' for function responses
        return [await tool_message_from_parts(content.parts or [])]
    elif content.role == "user":
        # Handle mixed content: can have both text parts and function responses
        parts = content.parts or []
        messages: list[ChatMessage] = []
        pending_content: list[InspectContent] = []

        for part in parts:
            read = _read_part(part)
            if isinstance(read, FunctionResponsePart):
                # Flush pending content as user message first
                if pending_content:
                    messages.append(ChatMessageUser(content=pending_content))
                    pending_content = []
                # Add tool message
                messages.append(await tool_message_from_parts([part]))
            elif isinstance(read, TextPart | InlineMediaPart | FileMediaPart):
                pending_content.extend(
                    parts_to_inspect_content([read], allow_file_data=True).content
                )
            else:
                # the provider can't send any of these in a user message
                logger.warning(f"Skipping a {type(read).__name__} in a user turn.")

        # Flush remaining content as user message
        if pending_content:
            messages.append(ChatMessageUser(content=pending_content))

        return messages if messages else [ChatMessageUser(content="")]
    else:
        raise ValueError(f"Unknown role in Google Content: {content.role}")


def _read_part(part: "Part") -> GooglePart:
    if (selection := unsupported_media_selection(part)) is not None:
        logger.warning(
            f"Ignoring {selection} on a Gemini part: keeping the whole file."
        )
    return google_part(part)


def _model_turn(parts: "list[Part]") -> InspectParts:
    """A model turn's content and tool calls.

    Its calls keep their reasoning anchors only where they matter to replay:
    in a turn with a signature or a server tool call.
    """
    turn = parts_to_inspect_content(
        [_read_part(part) for part in parts], allow_file_data=True
    )
    if any(
        isinstance(c, ContentToolUse)
        or (isinstance(c, ContentReasoning) and c.redacted and c.reasoning)
        for c in turn.content
    ):
        return turn
    return turn._replace(
        content=[c for c in turn.content if gemini_anchor_call_id(c) is None]
    )


async def tool_message_from_parts(parts: "list[Part]") -> ChatMessageTool:
    """Create ChatMessageTool from Parts with function_response.

    Args:
        parts: List of Google Part objects containing function_response.

    Returns:
        ChatMessageTool object.
    """
    # Find the first function_response part
    for part in map(google_part, parts):
        if isinstance(part, FunctionResponsePart):
            function_name = part.name
            response_content = part.response

            # Gemini documents `output` and `error`; the SDK sends `result`, and
            # older Inspect requests sent `content`
            error: ToolCallError | None = None
            if isinstance(response_content, dict):
                key = next(
                    (
                        k
                        for k in ("output", "result", "content")
                        if response_content.get(k) is not None
                    ),
                    None,
                )
                if response_content.get("error"):
                    error = ToolCallError(
                        "unknown", _response_text(response_content["error"])
                    )
                if key is not None:
                    text = _response_text(response_content[key])
                elif error is not None:
                    text = error.message
                else:
                    text = _response_text(response_content)
            else:
                text = str(response_content)

            return ChatMessageTool(
                function=function_name,
                content=text,
                tool_call_id=part.id or f"{function_name}_{uuid()}",
                error=error,
            )

    # Shouldn't happen if caller checks properly
    raise ValueError("No function_response found in parts")


def _response_text(value: Any) -> str:
    """A function response value as text, with dicts and lists as JSON.

    Values may hold Pydantic models, such as the MCP content blocks that
    `FunctionResponse.from_mcp_response()` puts in `result`.
    """
    if isinstance(value, dict | list):
        return json.dumps(
            value, default=lambda v: to_jsonable_python(v, exclude_none=True)
        )
    return str(value)
