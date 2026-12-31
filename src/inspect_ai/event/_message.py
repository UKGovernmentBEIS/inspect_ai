from typing import Literal

from pydantic import Field

from inspect_ai.event._base import BaseEvent
from inspect_ai.model._chat_message import ChatMessage


class MessageEvent(BaseEvent):
    """A message added to the conversation by neither a model call nor a tool call.

    A conversation's messages normally travel with the events that produced
    them: a `ModelEvent` carries its input and output, and a `ToolEvent`
    names the message its result became (`ToolEvent.message_id`). This event
    records a message that no such event carries, such as a user turn added
    after the final model call, an error recorded as a message after the
    model's final response, or a prompt that was never answered, so that the
    conversation can be rebuilt from the transcript's events alone.
    """

    event: Literal["message"] = Field(default="message")
    """Event type."""

    message: ChatMessage
    """The message added to the conversation."""
