"""Tests for Anthropic model API conversion functions."""

import warnings
from typing import Any

import pytest
from anthropic.types import (
    AssistantMessageParam,
    CitationsConfigParam,
    DocumentBlockParam,
    Message,
    MessageParam,
    PlainTextSourceParam,
    TextBlock,
    ThinkingBlock,
    ToolResultBlockParam,
    ToolUseBlock,
    Usage,
    UserMessageParam,
)

from inspect_ai._util.content import (
    ContentDocument,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai.model import model_output_from_anthropic
from inspect_ai.model._chat_message import ChatMessageAssistant
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers.anthropic import (
    message_block_params,
    normalize_document_citations,
)


async def test_model_output_from_anthropic_basic() -> None:
    """Test basic Message conversion to ModelOutput."""
    message = Message(
        id="msg_123",
        model="claude-3-5-sonnet-20241022",
        role="assistant",
        content=[TextBlock(type="text", text="Hello! How can I help you today?")],
        type="message",
        stop_reason="end_turn",
        stop_sequence=None,
        usage=Usage(
            input_tokens=10,
            output_tokens=20,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    assert result.model == "claude-3-5-sonnet-20241022"
    assert len(result.choices) == 1
    assert isinstance(result.choices[0].message, ChatMessageAssistant)
    assert result.choices[0].stop_reason == "stop"
    assert result.usage is not None
    assert result.usage.input_tokens == 10
    assert result.usage.output_tokens == 20
    assert result.usage.total_tokens == 30

    # Check content
    message_obj = result.choices[0].message
    assert isinstance(message_obj.content, list)
    assert len(message_obj.content) == 1
    assert isinstance(message_obj.content[0], ContentText)
    assert message_obj.content[0].text == "Hello! How can I help you today?"


async def test_message_block_params_enables_document_citations() -> None:
    document = ContentDocument(
        document="data:text/plain;base64,SGVsbG8=",
        citations=True,
    )

    document_block = (await message_block_params(document))[0]

    assert document_block["type"] == "document"
    assert document_block.get("citations") == {"enabled": True}


async def test_message_block_params_omits_document_citations_by_default() -> None:
    document = ContentDocument(document="data:text/plain;base64,SGVsbG8=")

    document_block = (await message_block_params(document))[0]

    assert document_block["type"] == "document"
    assert "citations" not in document_block


async def test_message_block_params_omits_citations_for_image_documents() -> None:
    document = ContentDocument(
        document="data:image/png;base64,iVBORw0KGgo=",
        citations=True,
    )

    document_block = (await message_block_params(document))[0]

    assert document_block["type"] == "document"
    assert "citations" not in document_block


def test_normalize_document_citations_enables_all_history_documents() -> None:
    first_document = DocumentBlockParam(
        type="document",
        source=PlainTextSourceParam(type="text", media_type="text/plain", data="Hello"),
    )
    last_document = DocumentBlockParam(
        type="document",
        source=PlainTextSourceParam(type="text", media_type="text/plain", data="World"),
        citations=CitationsConfigParam(enabled=True),
    )
    messages: list[MessageParam] = [
        UserMessageParam(role="user", content=[first_document]),
        AssistantMessageParam(role="assistant", content="Acknowledged."),
        UserMessageParam(role="user", content=[last_document]),
    ]

    normalize_document_citations(messages)

    assert first_document.get("citations") == {"enabled": True}
    assert last_document.get("citations") == {"enabled": True}


def test_normalize_document_citations_enables_tool_result_documents() -> None:
    history_document = DocumentBlockParam(
        type="document",
        source=PlainTextSourceParam(type="text", media_type="text/plain", data="Hello"),
    )
    tool_document = DocumentBlockParam(
        type="document",
        source=PlainTextSourceParam(type="text", media_type="text/plain", data="World"),
        citations=CitationsConfigParam(enabled=True),
    )
    tool_result = ToolResultBlockParam(
        type="tool_result",
        tool_use_id="tool-1",
        content=[tool_document],
    )
    messages: list[MessageParam] = [
        UserMessageParam(role="user", content=[history_document]),
        UserMessageParam(role="user", content=[tool_result]),
    ]

    normalize_document_citations(messages)

    assert history_document.get("citations") == {"enabled": True}
    assert tool_document.get("citations") == {"enabled": True}


async def test_model_output_from_anthropic_with_tool_use() -> None:
    """Test Message with tool use conversion."""
    message = Message(
        id="msg_456",
        model="claude-3-5-sonnet-20241022",
        role="assistant",
        content=[
            TextBlock(type="text", text="Let me check the weather for you."),
            ToolUseBlock(
                type="tool_use",
                id="toolu_123",
                name="get_weather",
                input={"location": "San Francisco"},
            ),
        ],
        type="message",
        stop_reason="tool_use",
        stop_sequence=None,
        usage=Usage(
            input_tokens=15,
            output_tokens=25,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "tool_calls"

    message_obj = result.choices[0].message
    assert isinstance(message_obj, ChatMessageAssistant)
    assert isinstance(message_obj.content, list)
    assert len(message_obj.content) == 1

    # Check text content
    assert isinstance(message_obj.content[0], ContentText)
    assert message_obj.content[0].text == "Let me check the weather for you."

    # Check tool calls are stored separately
    assert message_obj.tool_calls is not None
    assert len(message_obj.tool_calls) == 1
    assert message_obj.tool_calls[0].id == "toolu_123"
    assert message_obj.tool_calls[0].function == "get_weather"
    assert message_obj.tool_calls[0].arguments == {"location": "San Francisco"}


async def test_model_output_from_anthropic_with_thinking() -> None:
    """Test Message with thinking blocks (reasoning) conversion."""
    message = Message(
        id="msg_789",
        model="claude-sonnet-4-6",
        role="assistant",
        content=[
            ThinkingBlock(
                type="thinking",
                thinking="Let me carefully consider this problem...",
                signature="thinking-sig-1",
            ),
            TextBlock(type="text", text="The answer is 42."),
        ],
        type="message",
        stop_reason="end_turn",
        stop_sequence=None,
        usage=Usage(
            input_tokens=50,
            output_tokens=150,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    message_obj = result.choices[0].message
    assert isinstance(message_obj, ChatMessageAssistant)
    assert isinstance(message_obj.content, list)
    assert len(message_obj.content) == 2

    # Check reasoning content
    assert isinstance(message_obj.content[0], ContentReasoning)
    assert "carefully consider" in (message_obj.content[0].summary or "")

    # Check text content
    assert isinstance(message_obj.content[1], ContentText)
    assert message_obj.content[1].text == "The answer is 42."


async def test_model_output_from_anthropic_dict_input() -> None:
    """Test conversion from dict representation of Message."""
    message_dict = {
        "id": "msg_dict",
        "model": "claude-3-5-sonnet-20241022",
        "role": "assistant",
        "content": [{"type": "text", "text": "Dict test response"}],
        "type": "message",
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 5,
            "output_tokens": 10,
        },
    }

    result = await model_output_from_anthropic(message_dict)

    assert isinstance(result, ModelOutput)
    assert result.model == "claude-3-5-sonnet-20241022"
    message_obj = result.choices[0].message
    assert isinstance(message_obj.content, list)
    assert len(message_obj.content) == 1
    assert isinstance(message_obj.content[0], ContentText)
    assert message_obj.content[0].text == "Dict test response"


async def test_model_output_from_anthropic_max_tokens_stop_reason() -> None:
    """Test Message with max_tokens stop reason."""
    message = Message(
        id="msg_max",
        model="claude-3-5-sonnet-20241022",
        role="assistant",
        content=[
            TextBlock(type="text", text="This response was cut off due to token limit")
        ],
        type="message",
        stop_reason="max_tokens",
        stop_sequence=None,
        usage=Usage(
            input_tokens=10,
            output_tokens=100,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "max_tokens"


async def test_model_output_from_anthropic_stop_sequence() -> None:
    """Test Message with stop_sequence stop reason."""
    message = Message(
        id="msg_stop_seq",
        model="claude-3-5-sonnet-20241022",
        role="assistant",
        content=[TextBlock(type="text", text="Response stopped early")],
        type="message",
        stop_reason="stop_sequence",
        stop_sequence="STOP",
        usage=Usage(
            input_tokens=10,
            output_tokens=15,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "stop"


async def test_model_output_from_anthropic_multiple_thinking_blocks() -> None:
    """Test Message with multiple thinking blocks."""
    message = Message(
        id="msg_multi_think",
        model="claude-sonnet-4-6",
        role="assistant",
        content=[
            ThinkingBlock(
                type="thinking",
                thinking="First reasoning step...",
                signature="thinking-sig-1",
            ),
            ThinkingBlock(
                type="thinking",
                thinking="Second reasoning step...",
                signature="thinking-sig-2",
            ),
            TextBlock(type="text", text="Final answer based on reasoning."),
        ],
        type="message",
        stop_reason="end_turn",
        stop_sequence=None,
        usage=Usage(
            input_tokens=30,
            output_tokens=80,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    message_obj = result.choices[0].message
    assert isinstance(message_obj.content, list)
    assert len(message_obj.content) == 3

    # Check both reasoning blocks
    assert isinstance(message_obj.content[0], ContentReasoning)
    assert "First reasoning step" in (message_obj.content[0].summary or "")

    assert isinstance(message_obj.content[1], ContentReasoning)
    assert "Second reasoning step" in (message_obj.content[1].summary or "")

    # Check text content
    assert isinstance(message_obj.content[2], ContentText)
    assert message_obj.content[2].text == "Final answer based on reasoning."


async def test_model_output_from_anthropic_mixed_content() -> None:
    """Test Message with mixed content types."""
    message = Message(
        id="msg_mixed",
        model="claude-3-5-sonnet-20241022",
        role="assistant",
        content=[
            TextBlock(type="text", text="I'll help with that."),
            ToolUseBlock(
                type="tool_use",
                id="toolu_456",
                name="search",
                input={"query": "test"},
            ),
            TextBlock(type="text", text="Based on the results..."),
        ],
        type="message",
        stop_reason="tool_use",
        stop_sequence=None,
        usage=Usage(
            input_tokens=20,
            output_tokens=40,
        ),
    )

    result = await model_output_from_anthropic(message)

    assert isinstance(result, ModelOutput)
    message_obj = result.choices[0].message
    assert isinstance(message_obj.content, list)
    assert len(message_obj.content) == 2

    # Verify content types in order (tool use is moved to tool_calls)
    assert isinstance(message_obj.content[0], ContentText)
    assert message_obj.content[0].text == "I'll help with that."
    assert isinstance(message_obj.content[1], ContentText)
    assert message_obj.content[1].text == "Based on the results..."

    # Verify tool call is stored separately
    assert message_obj.tool_calls is not None
    assert len(message_obj.tool_calls) == 1
    assert message_obj.tool_calls[0].function == "search"


async def test_messages_from_anthropic_reads_beta_client_history() -> None:
    """History holding a beta client's reply blocks converts like the non-beta ones.

    Appending `response.content` to the history is how the SDK continues a
    conversation, so a beta client puts its own block classes there.
    """
    from anthropic.types.beta import BetaMessage

    from inspect_ai.model import messages_from_anthropic

    reply = BetaMessage.model_validate(
        {
            "id": "msg_beta",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": [
                {"type": "thinking", "thinking": "Look it up.", "signature": "sig"},
                {
                    "type": "text",
                    "text": "Reykjavik is the capital.",
                    "citations": [
                        {
                            "type": "web_search_result_location",
                            "cited_text": "Reykjavik is the capital of Iceland.",
                            "encrypted_index": "idx",
                            "title": "Iceland",
                            "url": "https://example.com/iceland",
                        }
                    ],
                },
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "lookup",
                    "input": {"q": "population"},
                },
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )
    history: list[Any] = [{"role": "assistant", "content": reply.content}]

    [message] = await messages_from_anthropic(history)

    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    reasoning, text = message.content
    assert isinstance(reasoning, ContentReasoning)
    assert reasoning.summary == "Look it up."
    assert isinstance(text, ContentText)
    assert text.citations is not None
    assert text.citations[0].cited_text == "Reykjavik is the capital of Iceland."
    assert message.tool_calls is not None
    assert message.tool_calls[0].function == "lookup"


@pytest.mark.parametrize("beta", [False, True])
async def test_messages_from_anthropic_skips_unsupported_citations(
    beta: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsupported citations (search_result_location or future types) warn and skip."""
    from anthropic.types.beta import BetaMessage

    from inspect_ai._util import logger as util_logger
    from inspect_ai.model import messages_from_anthropic

    monkeypatch.setattr(util_logger, "_warned", [])
    msg_cls = BetaMessage if beta else Message
    reply = msg_cls.model_construct(
        id="msg_cit",
        type="message",
        role="assistant",
        model="claude-opus-4-8",
        content=[
            {
                "type": "text",
                "text": "Mixed citations.",
                "citations": [
                    {
                        "type": "search_result_location",
                        "cited_text": "From custom search.",
                        "source": "doc-1",
                        "title": "Search Result",
                        "search_result_index": 0,
                        "start_block_index": 0,
                        "end_block_index": 1,
                    },
                    {
                        "type": "web_search_result_location",
                        "cited_text": "Reykjavik is the capital of Iceland.",
                        "encrypted_index": "idx",
                        "title": "Iceland",
                        "url": "https://example.com/iceland",
                    },
                    {
                        "type": "future_citation_location",
                        "cited_text": "From the future.",
                    },
                ],
            },
            {
                "type": "text",
                "text": "Only unsupported citation.",
                "citations": [
                    {
                        "type": "search_result_location",
                        "cited_text": "Only this.",
                        "source": "doc-2",
                        "title": "Other",
                        "search_result_index": 1,
                        "start_block_index": 0,
                        "end_block_index": 1,
                    }
                ],
            },
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "lookup",
                "input": {"q": "population"},
            },
        ],
        stop_reason="tool_use",
        stop_sequence=None,
        usage={"input_tokens": 1, "output_tokens": 1},
    )
    history: list[Any] = [{"role": "assistant", "content": reply.content}]

    [message] = await messages_from_anthropic(history)

    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    mixed_text, only_unsupported_text = message.content
    assert isinstance(mixed_text, ContentText)
    assert mixed_text.citations is not None
    assert len(mixed_text.citations) == 1
    assert mixed_text.citations[0].cited_text == "Reykjavik is the capital of Iceland."
    assert isinstance(only_unsupported_text, ContentText)
    assert only_unsupported_text.citations is None
    assert message.tool_calls is not None
    assert message.tool_calls[0].function == "lookup"
    assert (
        "Anthropic citation type 'search_result_location' is not supported and was skipped."
        in caplog.text
    )
    assert (
        "Anthropic citation type 'future_citation_location' is not supported and was skipped."
        in caplog.text
    )


async def test_messages_from_anthropic_skips_unsupported_dict_citations(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User text blocks with dict search_result_location citations warn and skip."""
    from inspect_ai._util import logger as util_logger
    from inspect_ai.model import messages_from_anthropic

    monkeypatch.setattr(util_logger, "_warned", [])
    history: list[Any] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "User cited text.",
                    "citations": [
                        {
                            "type": "search_result_location",
                            "cited_text": "From custom search.",
                            "source": "doc-1",
                            "title": "Search Result",
                            "search_result_index": 0,
                            "start_block_index": 0,
                            "end_block_index": 1,
                        },
                        {
                            "type": "web_search_result_location",
                            "cited_text": "Reykjavik is the capital of Iceland.",
                            "encrypted_index": "idx",
                            "title": "Iceland",
                            "url": "https://example.com/iceland",
                        },
                    ],
                },
                {
                    "type": "text",
                    "text": "Only unsupported user citation.",
                    "citations": [
                        {
                            "type": "search_result_location",
                            "cited_text": "Only this.",
                            "source": "doc-2",
                            "title": "Other",
                            "search_result_index": 1,
                            "start_block_index": 0,
                            "end_block_index": 1,
                        }
                    ],
                },
            ],
        }
    ]

    [message] = await messages_from_anthropic(history)

    assert isinstance(message.content, list)
    mixed_text, only_unsupported_text = message.content
    assert isinstance(mixed_text, ContentText)
    assert mixed_text.citations is not None
    assert len(mixed_text.citations) == 1
    assert mixed_text.citations[0].cited_text == "Reykjavik is the capital of Iceland."
    assert isinstance(only_unsupported_text, ContentText)
    assert only_unsupported_text.citations is None
    assert (
        "Anthropic citation type 'search_result_location' is not supported and was skipped."
        in caplog.text
    )


async def test_messages_from_anthropic_beta_web_search_parity() -> None:
    """Beta web_search_tool_result matches non-beta error/result with no serializer warnings."""
    from anthropic.types.beta import BetaMessage

    from inspect_ai.model import messages_from_anthropic

    def make_payload(beta: bool) -> dict[str, Any]:
        caller = {"caller": {"type": "direct"}} if beta else {}
        return {
            "id": "msg_ws",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": [
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_err",
                    "name": "web_search",
                    "input": {"query": "iceland"},
                    **caller,
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_err",
                    "content": {
                        "type": "web_search_tool_result_error",
                        "error_code": "unavailable",
                    },
                    **caller,
                },
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_ok",
                    "name": "web_search",
                    "input": {"query": "norway"},
                    **caller,
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_ok",
                    "content": [
                        {
                            "type": "web_search_result",
                            "encrypted_content": "enc",
                            "title": "Norway",
                            "url": "https://example.com/norway",
                            "page_age": "1d",
                        }
                    ],
                    **caller,
                },
            ],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    non_beta_reply = Message.model_validate(make_payload(beta=False))
    beta_reply = BetaMessage.model_validate(make_payload(beta=True))

    non_beta_history: list[Any] = [
        {"role": "assistant", "content": non_beta_reply.content}
    ]
    beta_history: list[Any] = [{"role": "assistant", "content": beta_reply.content}]

    [non_beta_msg] = await messages_from_anthropic(non_beta_history)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        [beta_msg] = await messages_from_anthropic(beta_history)

    assert [str(w.message) for w in caught] == []
    assert isinstance(non_beta_msg, ChatMessageAssistant)
    assert isinstance(beta_msg, ChatMessageAssistant)
    assert isinstance(non_beta_msg.content, list)
    assert isinstance(beta_msg.content, list)
    assert beta_msg.content == non_beta_msg.content

    err_use, ok_use = beta_msg.content
    assert isinstance(err_use, ContentToolUse)
    assert err_use.error == "unavailable"
    assert isinstance(ok_use, ContentToolUse)
    assert ok_use.error is None


async def test_messages_from_anthropic_beta_web_search_preserves_unrecognized_error_code() -> (
    None
):
    """Leniently constructed beta web search errors/results do not fail re-validation."""
    from anthropic.types.beta import BetaMessage

    from inspect_ai.model import messages_from_anthropic

    def make_reply(beta: bool) -> Message | BetaMessage:
        cls = BetaMessage if beta else Message
        caller = {"caller": {"type": "direct"}} if beta else {}
        return cls.model_construct(
            id="msg_ws_future",
            type="message",
            role="assistant",
            model="claude-opus-4-8",
            content=[
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_future_err",
                    "name": "web_search",
                    "input": {"query": "iceland"},
                    **caller,
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_future_err",
                    "content": {
                        "type": "web_search_tool_result_error",
                        "error_code": "timeout",
                    },
                    **caller,
                },
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_lenient",
                    "name": "web_search",
                    "input": {"query": "norway"},
                    **caller,
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_lenient",
                    "content": [
                        {
                            "type": "web_search_result",
                            "encrypted_content": "enc",
                            "title": None,
                            "url": "https://example.com/norway",
                        }
                    ],
                    **caller,
                },
            ],
            stop_reason="end_turn",
            stop_sequence=None,
            usage={"input_tokens": 1, "output_tokens": 1},
        )

    non_beta_history: list[Any] = [
        {"role": "assistant", "content": make_reply(beta=False).content}
    ]
    beta_history: list[Any] = [
        {"role": "assistant", "content": make_reply(beta=True).content}
    ]

    [non_beta_msg] = await messages_from_anthropic(non_beta_history)
    [beta_msg] = await messages_from_anthropic(beta_history)

    assert isinstance(non_beta_msg, ChatMessageAssistant)
    assert isinstance(beta_msg, ChatMessageAssistant)
    assert isinstance(beta_msg.content, list)
    assert beta_msg.content == non_beta_msg.content

    err_use, ok_use = beta_msg.content
    assert isinstance(err_use, ContentToolUse)
    assert err_use.error == "timeout"
    assert isinstance(ok_use, ContentToolUse)
    assert ok_use.error is None
