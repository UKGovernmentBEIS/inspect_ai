from typing import TYPE_CHECKING, Any, Union, cast

from inspect_ai.model._chat_message import ChatMessage, ChatMessageSystem

if TYPE_CHECKING:
    from anthropic.types import Message, MessageParam

from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers.providers import validate_anthropic_client


async def messages_from_anthropic(
    messages: "list[MessageParam]", system_message: str | None = None
) -> list[ChatMessage]:
    """Convert OpenAI Responses API messages into Inspect messages.

    Args:
        messages: OpenAI Responses API Messages
        system_message: System message accompanying messages (optional).
    """
    validate_anthropic_client("messages_from_anthropic()")

    from inspect_ai.agent._bridge.anthropic_api_impl import (
        messages_from_anthropic_input,
    )

    chat_messages = await messages_from_anthropic_input(messages, tools=[])
    if system_message:
        chat_messages.insert(0, ChatMessageSystem(content=system_message))
    return chat_messages


async def model_output_from_anthropic(
    message: Union["Message", dict[str, Any]],
) -> ModelOutput:
    """Convert Anthropic Message response into Inspect `ModelOutput`

    Args:
        message: Anthropic `Message` object or dict that can converted into one.

    Raises:
        ValidationError: If the `dict` can't be converted into a `Message`.
    """
    validate_anthropic_client("model_output_from_anthropic()")

    from anthropic._models import (
        construct_type,  # noqa: PLC2701  # anthropic has no public way to build a Message without validating it; advisor blocks are validated against the beta schema, which the non-beta Message rejects
    )
    from anthropic.types import Message
    from anthropic.types.beta import BetaMessage

    from inspect_ai.model._providers.anthropic import model_output_from_message

    if isinstance(message, dict):
        if _has_advisor_blocks(message):
            # the non-beta schema has no advisor blocks: validate against the
            # beta one, then build the object the Anthropic client returns
            validated = BetaMessage.model_validate(message)
            message = cast(
                Message,
                construct_type(
                    value=validated.model_dump(
                        mode="json", by_alias=True, exclude_unset=True
                    ),
                    type_=Message,
                ),
            )
        else:
            message = Message.model_validate(message)

    model_output, _ = await model_output_from_message(
        client=None, model=None, message=message, tools=[]
    )
    return model_output


def _has_advisor_blocks(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict)
        and (
            block.get("type") == "advisor_tool_result"
            or (
                block.get("type") == "server_tool_use"
                and block.get("name") == "advisor"
            )
        )
        for block in content
    )
