"""Readable reasoning text of an assistant message."""

from inspect_ai._util.content import ContentReasoning
from inspect_ai.model._chat_message import ChatMessageAssistant
from inspect_ai.model._openrouter_reasoning import (
    OPENROUTER_REASONING_DETAILS_SIGNATURE,
)


def readable_reasoning(message: ChatMessageAssistant) -> str | None:
    """The message's readable reasoning, one string for all its reasoning blocks.

    For each block in order: its `reasoning` if it is not redacted and not
    empty, else its `summary` if set, joined with a blank line. An OpenRouter
    block whose details failed to parse (its `reasoning` is the raw details
    JSON) adds nothing. Signatures and encrypted reasoning are never used.
    """
    if isinstance(message.content, str):
        return None
    texts = [
        text
        for block in message.content
        if isinstance(block, ContentReasoning)
        and (text := _block_text(block)) is not None
    ]
    return "\n\n".join(texts) or None


def _block_text(block: ContentReasoning) -> str | None:
    if block.signature == f"{OPENROUTER_REASONING_DETAILS_SIGNATURE}{block.reasoning}":
        return None
    if not block.redacted and block.reasoning:
        return block.reasoning
    return block.summary or None
