"""Tests for OpenAI model API conversion functions."""

import pytest
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessage,
)
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_message_function_tool_call import Function
from openai.types.completion_usage import CompletionUsage, PromptTokensDetails
from openai.types.responses import (
    Response,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseUsage,
)
from openai.types.responses.mcp_tool_call_error import (
    HTTPError,
    McpProtocolError,
    McpToolCallError,
    McpToolExecutionError,
)
from openai.types.responses.response_output_item import McpCall
from openai.types.responses.response_usage import (
    InputTokensDetails,
    OutputTokensDetails,
)

from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai._util.json import to_json_str_safe
from inspect_ai.model import (
    model_output_from_openai,
    model_output_from_openai_responses,
)
from inspect_ai.model._chat_message import (
    ChatMessageAssistant,
)
from inspect_ai.model._model_output import ModelOutput, ModelUsage, StopReason
from inspect_ai.model._openai import (
    chat_message_assistant_from_openai,
    openai_chat_choices,
    openai_completion_usage,
)
from inspect_ai.model._openai_responses import (
    mcp_call_to_tool_use,
    reasoning_from_responses_reasoning,
    responses_reasoning_from_reasoning,
    tool_use_to_mcp_call_param,
)


async def test_model_output_from_openai_basic() -> None:
    """Test basic ChatCompletion conversion to ModelOutput."""
    completion = ChatCompletion(
        id="chatcmpl-123",
        model="gpt-4",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Hello! How can I help you today?",
                ),
                finish_reason="stop",
                logprobs=None,
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=10,
            completion_tokens=20,
            total_tokens=30,
        ),
    )

    result = await model_output_from_openai(completion)

    assert isinstance(result, ModelOutput)
    assert result.model == "gpt-4"
    assert len(result.choices) == 1
    assert isinstance(result.choices[0].message, ChatMessageAssistant)
    assert result.choices[0].message.content == "Hello! How can I help you today?"
    assert result.choices[0].stop_reason == "stop"
    assert result.usage is not None
    assert result.usage.input_tokens == 10
    assert result.usage.output_tokens == 20
    assert result.usage.total_tokens == 30
    assert result.response_id == "chatcmpl-123"


async def test_model_output_from_openai_with_tool_calls() -> None:
    """Test ChatCompletion with tool calls conversion."""
    from openai.types.chat.chat_completion_message_function_tool_call import (
        ChatCompletionMessageFunctionToolCall,
    )

    completion = ChatCompletion(
        id="chatcmpl-456",
        model="gpt-4",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        ChatCompletionMessageFunctionToolCall(
                            id="call_123",
                            type="function",
                            function=Function(
                                name="get_weather",
                                arguments='{"location": "San Francisco"}',
                            ),
                        )
                    ],
                ),
                finish_reason="tool_calls",
                logprobs=None,
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=15,
            completion_tokens=25,
            total_tokens=40,
        ),
    )

    result = await model_output_from_openai(completion)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "tool_calls"
    message = result.choices[0].message
    assert isinstance(message, ChatMessageAssistant)
    # Tool calls are stored in the message's tool_calls attribute
    assert hasattr(message, "tool_calls")
    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].function == "get_weather"


async def test_chat_completion_openrouter_reasoning_details() -> None:
    details = [
        {
            "type": "reasoning.text",
            "text": "I should answer directly.",
            "format": "unknown",
            "index": 0,
        }
    ]
    message = ChatCompletionMessage.model_construct(
        role="assistant",
        content="Final answer",
        reasoning_details=details,
    )

    result = chat_message_assistant_from_openai("gpt-4o", message, [])

    assert isinstance(result.content, list)
    assert isinstance(result.content[0], ContentReasoning)
    assert result.content[0].reasoning == "I should answer directly."
    assert "reasoning.text" not in result.content[0].reasoning
    assert result.content[0].signature is not None
    assert isinstance(result.content[1], ContentText)
    assert result.content[1].text == "Final answer"


@pytest.mark.parametrize(
    "content",
    ["<think>The answer is Paris.</think>", "<think>The answer is Paris.</think>\n\n"],
)
def test_chat_message_assistant_from_openai_think_only(content: str) -> None:
    message = ChatCompletionMessage(role="assistant", content=content)

    result = chat_message_assistant_from_openai("model", message, [])

    assert isinstance(result.content, list)
    assert isinstance(result.content[0], ContentReasoning)
    assert result.content[0].reasoning == "The answer is Paris."
    assert isinstance(result.content[1], ContentText)
    assert result.content[1].text == ""
    assert result.text == ""


def test_chat_message_assistant_from_openai_think_then_text() -> None:
    message = ChatCompletionMessage(
        role="assistant", content="<think>Capital of France.</think>\n\nParis"
    )

    result = chat_message_assistant_from_openai("model", message, [])

    assert isinstance(result.content, list)
    assert isinstance(result.content[0], ContentReasoning)
    assert result.content[0].reasoning == "Capital of France."
    assert isinstance(result.content[1], ContentText)
    assert result.content[1].text == "Paris"


def test_chat_message_assistant_from_openai_think_only_refusal() -> None:
    message = ChatCompletionMessage(
        role="assistant", content="<think>r</think>", refusal="I can't help"
    )

    result = chat_message_assistant_from_openai("model", message, [])

    assert isinstance(result.content, list)
    assert isinstance(result.content[0], ContentReasoning)
    assert isinstance(result.content[1], ContentText)
    assert result.content[1].text == "I can't help"
    assert result.content[1].refusal is True


async def test_model_output_from_openai_dict_input() -> None:
    """Test conversion from dict representation of ChatCompletion."""
    completion_dict = {
        "id": "chatcmpl-789",
        "model": "gpt-3.5-turbo",
        "object": "chat.completion",
        "created": 1234567890,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Test response"},
                "finish_reason": "stop",
                "logprobs": None,
            }
        ],
        "usage": {
            "prompt_tokens": 5,
            "completion_tokens": 10,
            "total_tokens": 15,
        },
    }

    result = await model_output_from_openai(completion_dict)

    assert isinstance(result, ModelOutput)
    assert result.model == "gpt-3.5-turbo"
    assert result.choices[0].message.content == "Test response"


async def test_model_output_from_openai_responses_basic() -> None:
    """Test basic Response conversion to ModelOutput."""
    response = Response.model_construct(
        id="resp-123",
        model="gpt-4o",
        object="response",
        created_at=1234567890,
        output=[
            ResponseOutputMessage(
                id="msg-123",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="This is a response.",
                        annotations=[],
                    )
                ],
            )
        ],
        parallel_tool_calls=True,
        tool_choice="auto",
        tools=[],
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=200,
            total_tokens=300,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
        incomplete_details=None,
        error=None,
    )

    result = await model_output_from_openai_responses(response)

    assert isinstance(result, ModelOutput)
    assert result.model == "gpt-4o"
    assert len(result.choices) == 1
    assert isinstance(result.choices[0].message, ChatMessageAssistant)
    assert result.choices[0].stop_reason == "stop"
    assert result.usage is not None
    assert result.usage.input_tokens == 100
    assert result.usage.output_tokens == 200
    assert result.usage.total_tokens == 300
    assert result.response_id == "resp-123"


async def test_model_output_from_openai_responses_with_reasoning() -> None:
    """Test Response with reasoning blocks conversion."""
    response = Response.model_construct(
        id="resp-456",
        model="o3-mini",
        object="response",
        created_at=1234567890,
        output=[
            ResponseReasoningItem(
                id="reasoning-1",
                type="reasoning",
                summary=[],
            ),
            ResponseOutputMessage(
                id="msg-456",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="The answer is 42.",
                        annotations=[],
                    )
                ],
            ),
        ],
        parallel_tool_calls=True,
        tool_choice="auto",
        tools=[],
        usage=ResponseUsage(
            input_tokens=50,
            output_tokens=150,
            total_tokens=200,
            input_tokens_details=InputTokensDetails(
                cached_tokens=10, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=50),
        ),
        incomplete_details=None,
        error=None,
    )

    result = await model_output_from_openai_responses(response)

    assert isinstance(result, ModelOutput)
    message = result.choices[0].message
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)

    # Should have both reasoning and text content
    has_reasoning = any(isinstance(c, ContentReasoning) for c in message.content)
    has_text = any(isinstance(c, ContentText) for c in message.content)
    assert has_reasoning
    assert has_text

    # Check usage includes reasoning tokens
    assert result.usage is not None
    assert result.usage.reasoning_tokens == 50
    assert result.usage.input_tokens_cache_read == 10


async def test_model_output_from_openai_responses_dict_input() -> None:
    """Test conversion from dict representation of Response."""
    response_dict = {
        "id": "resp-789",
        "model": "gpt-4o",
        "object": "response",
        "created_at": 1234567890,
        "output": [
            {
                "id": "msg-789",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Dict test response",
                        "annotations": [],
                    }
                ],
            }
        ],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": 20,
            "output_tokens": 30,
            "total_tokens": 50,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }

    result = await model_output_from_openai_responses(response_dict)

    assert isinstance(result, ModelOutput)
    assert result.model == "gpt-4o"
    assert result.usage is not None
    assert result.usage.input_tokens == 20


async def test_model_output_from_openai_responses_with_refusal() -> None:
    """Test Response with refusal content."""
    response = Response.model_construct(
        id="resp-refusal",
        model="gpt-4o",
        object="response",
        created_at=1234567890,
        output=[
            ResponseOutputMessage(
                id="msg-refusal",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputRefusal(
                        type="refusal",
                        refusal="I cannot help with that request.",
                    )
                ],
            )
        ],
        usage=ResponseUsage(
            input_tokens=10,
            output_tokens=10,
            total_tokens=20,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
        incomplete_details=None,
        error=None,
    )

    result = await model_output_from_openai_responses(response)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "stop"


async def test_model_output_from_openai_multiple_choices() -> None:
    """Test ChatCompletion with multiple choices (n > 1)."""
    completion = ChatCompletion(
        id="chatcmpl-multi",
        model="gpt-4",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="First response",
                ),
                finish_reason="stop",
                logprobs=None,
            ),
            Choice(
                index=1,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Second response",
                ),
                finish_reason="stop",
                logprobs=None,
            ),
        ],
        usage=CompletionUsage(
            prompt_tokens=10,
            completion_tokens=20,
            total_tokens=30,
        ),
    )

    result = await model_output_from_openai(completion)

    assert isinstance(result, ModelOutput)
    assert len(result.choices) == 2
    assert result.choices[0].message.content == "First response"
    assert result.choices[1].message.content == "Second response"


async def test_model_output_from_openai_length_stop_reason() -> None:
    """Test ChatCompletion with length finish reason."""
    completion = ChatCompletion(
        id="chatcmpl-length",
        model="gpt-3.5-turbo",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="This response was cut off due to",
                ),
                finish_reason="length",
                logprobs=None,
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=10,
            completion_tokens=100,
            total_tokens=110,
        ),
    )

    result = await model_output_from_openai(completion)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "max_tokens"


def test_openai_chat_choices_stop_reason_to_finish_reason() -> None:
    """Chat Completions conversion maps truncation stop reasons to finish_reason=length."""

    def finish_reason(stop_reason: StopReason) -> str:
        output = ModelOutput.from_content(
            model="mock/test",
            content="partial response",
            stop_reason=stop_reason,
        )
        return openai_chat_choices(output.choices)[0].finish_reason

    assert finish_reason("max_tokens") == "length"
    assert finish_reason("model_length") == "length"
    assert finish_reason("stop") == "stop"


async def test_model_output_from_openai_cache_token_normalization() -> None:
    """Test that input_tokens excludes cached tokens for OpenAI Chat Completions."""
    completion = ChatCompletion(
        id="chatcmpl-cache",
        model="gpt-4o-mini",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Hello!",
                ),
                finish_reason="stop",
                logprobs=None,
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=1000,
            completion_tokens=50,
            total_tokens=1050,
            prompt_tokens_details=PromptTokensDetails(cached_tokens=600),
        ),
    )

    result = await model_output_from_openai(completion)

    assert result.usage is not None
    # input_tokens should exclude cached tokens: 1000 - 600 = 400
    assert result.usage.input_tokens == 400
    assert result.usage.input_tokens_cache_read == 600
    assert result.usage.output_tokens == 50
    assert result.usage.total_tokens == 1050


async def test_model_output_from_openai_cache_write_token_normalization() -> None:
    """Test that cache writes are preserved and excluded from input tokens."""
    completion = ChatCompletion(
        id="chatcmpl-cache-write",
        model="gpt-5.6",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Hello!",
                ),
                finish_reason="stop",
                logprobs=None,
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=1000,
            completion_tokens=50,
            total_tokens=1050,
            prompt_tokens_details=PromptTokensDetails(
                cached_tokens=600, cache_write_tokens=80
            ),
        ),
    )

    result = await model_output_from_openai(completion)

    assert result.usage is not None
    assert result.usage.input_tokens == 320
    assert result.usage.input_tokens_cache_read == 600
    assert result.usage.input_tokens_cache_write == 80
    assert result.usage.output_tokens == 50
    assert result.usage.total_tokens == 1050


def test_openai_completion_usage_round_trips_reasoning_tokens() -> None:
    """Test outbound Chat Completions usage keeps reasoning tokens."""
    usage = ModelUsage(
        input_tokens=10,
        output_tokens=120,
        total_tokens=130,
        reasoning_tokens=80,
    )

    result = openai_completion_usage(usage)

    assert result.completion_tokens == 120
    assert result.completion_tokens_details is not None
    assert result.completion_tokens_details.reasoning_tokens == 80


def test_openai_completion_usage_omits_reasoning_tokens_when_none() -> None:
    """Test outbound usage has no completion details without reasoning tokens."""
    usage = ModelUsage(input_tokens=10, output_tokens=120, total_tokens=130)

    result = openai_completion_usage(usage)

    assert result.completion_tokens_details is None


def test_openai_completion_usage_round_trips_cache_details() -> None:
    """Test outbound Chat Completions usage keeps cache reads and writes."""
    usage = ModelUsage(
        input_tokens=320,
        output_tokens=50,
        total_tokens=1050,
        input_tokens_cache_read=600,
        input_tokens_cache_write=80,
    )

    result = openai_completion_usage(usage)

    assert result.prompt_tokens == 1000
    assert result.completion_tokens == 50
    assert result.total_tokens == 1050
    assert result.prompt_tokens_details is not None
    assert result.prompt_tokens_details.cached_tokens == 600
    assert result.prompt_tokens_details.cache_write_tokens == 80


async def test_model_output_from_openai_no_cache_tokens() -> None:
    """Test that input_tokens is unchanged when there are no cached tokens."""
    completion = ChatCompletion(
        id="chatcmpl-nocache",
        model="gpt-4o-mini",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Hello!",
                ),
                finish_reason="stop",
                logprobs=None,
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=500,
            completion_tokens=50,
            total_tokens=550,
        ),
    )

    result = await model_output_from_openai(completion)

    assert result.usage is not None
    # No cache, input_tokens should equal prompt_tokens
    assert result.usage.input_tokens == 500
    assert result.usage.input_tokens_cache_read is None
    assert result.usage.total_tokens == 550


async def test_model_output_from_openai_responses_cache_normalization() -> None:
    """Test that input_tokens excludes cached tokens for OpenAI Responses API."""
    response = Response(
        id="resp-cache",
        created_at=1234567890,
        model="gpt-4o-mini",
        object="response",
        output=[
            ResponseOutputMessage(
                id="msg-1",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="Hello!",
                        annotations=[],
                    )
                ],
            )
        ],
        tool_choice="auto",
        tools=[],
        parallel_tool_calls=False,
        usage=ResponseUsage(
            input_tokens=1000,
            output_tokens=50,
            total_tokens=1050,
            input_tokens_details=InputTokensDetails(
                cached_tokens=600, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    result = await model_output_from_openai_responses(response)

    assert result.usage is not None
    # input_tokens should exclude cached tokens: 1000 - 600 = 400
    assert result.usage.input_tokens == 400
    assert result.usage.input_tokens_cache_read == 600
    assert result.usage.output_tokens == 50
    assert result.usage.total_tokens == 1050


# --- Tests for reasoning_from_responses_reasoning (ingest) ---


def test_reasoning_from_responses_both_content_and_encrypted() -> None:
    """When both content and encrypted_content exist, readable goes to summary."""
    item = ResponseReasoningItem.model_construct(
        id="rs_123",
        type="reasoning",
        content=[{"type": "reasoning_text", "text": "readable thinking"}],
        encrypted_content="ENCRYPTED_BLOB",
        summary=[],
    )
    result = reasoning_from_responses_reasoning(item)
    assert result.reasoning == "ENCRYPTED_BLOB"
    assert result.summary == "readable thinking"
    assert result.redacted is True
    assert result.signature == "rs_123"


def test_reasoning_from_responses_empty_content_and_encrypted() -> None:
    """Present-but-empty content still preserves encrypted reasoning."""
    item = ResponseReasoningItem.model_construct(
        id="rs_empty",
        type="reasoning",
        content=[{"type": "reasoning_text", "text": ""}],
        encrypted_content="ENCRYPTED_BLOB",
        summary=[],
    )
    result = reasoning_from_responses_reasoning(item)
    assert result.reasoning == "ENCRYPTED_BLOB"
    assert result.summary == ""
    assert result.redacted is True
    assert result.signature == "rs_empty"


def test_reasoning_from_responses_only_encrypted() -> None:
    """When only encrypted_content exists, store it in reasoning as redacted."""
    item = ResponseReasoningItem.model_construct(
        id="rs_456",
        type="reasoning",
        content=None,
        encrypted_content="ENCRYPTED_ONLY",
        summary=[],
    )
    result = reasoning_from_responses_reasoning(item)
    assert result.reasoning == "ENCRYPTED_ONLY"
    assert result.redacted is True
    assert result.summary is None


def test_reasoning_from_responses_only_content() -> None:
    """When only content exists (no encryption), store readable text normally."""
    item = ResponseReasoningItem.model_construct(
        id="rs_789",
        type="reasoning",
        content=[{"type": "reasoning_text", "text": "just thinking"}],
        encrypted_content=None,
        summary=[{"type": "summary_text", "text": "a summary"}],
    )
    result = reasoning_from_responses_reasoning(item)
    assert result.reasoning == "just thinking"
    assert result.redacted is False
    assert result.summary == "a summary"


def test_reasoning_from_responses_encrypted_with_api_summary() -> None:
    """When encrypted with API summary but no content, summary is used."""
    item = ResponseReasoningItem.model_construct(
        id="rs_sum",
        type="reasoning",
        content=None,
        encrypted_content="ENCRYPTED",
        summary=[{"type": "summary_text", "text": "API summary"}],
    )
    result = reasoning_from_responses_reasoning(item)
    assert result.reasoning == "ENCRYPTED"
    assert result.summary == "API summary"
    assert result.redacted is True


def test_reasoning_from_responses_content_encrypted_and_summary() -> None:
    """All three present: readable -> reasoning, API summary -> summary, encrypted -> internal.

    For visible-CoT models, redacted is False and the encrypted blob is
    stashed in `internal` so it can be restored on replay.
    """
    item = ResponseReasoningItem.model_construct(
        id="rs_all",
        type="reasoning",
        content=[{"type": "reasoning_text", "text": "raw cot thinking"}],
        encrypted_content="ENCRYPTED_BLOB",
        summary=[{"type": "summary_text", "text": "API summary"}],
    )
    result = reasoning_from_responses_reasoning(item)
    assert result.reasoning == "raw cot thinking"
    assert result.summary == "API summary"
    assert result.redacted is False
    assert result.signature == "rs_all"
    assert result.internal == {"reasoning_encrypted_content": "ENCRYPTED_BLOB"}


# --- Tests for responses_reasoning_from_reasoning (replay) ---


def test_replay_redacted_with_summary() -> None:
    """Redacted format: encrypted in reasoning, readable text not sent back as content."""
    content = ContentReasoning(
        reasoning="ENCRYPTED_BLOB",
        summary="readable thinking",
        redacted=True,
        signature="rs_123",
    )
    result = responses_reasoning_from_reasoning(content)
    assert result["encrypted_content"] == "ENCRYPTED_BLOB"
    # OpenAI API requires content to be empty when encrypted_content is present
    assert list(result["content"]) == []
    assert list(result["summary"]) == []
    assert result["id"] == "rs_123"


def test_replay_redacted_no_summary() -> None:
    """Redacted with no summary: only encrypted content, no readable content."""
    content = ContentReasoning(
        reasoning="ENCRYPTED_BLOB",
        redacted=True,
        signature="rs_456",
    )
    result = responses_reasoning_from_reasoning(content)
    assert result["encrypted_content"] == "ENCRYPTED_BLOB"
    assert list(result["content"]) == []
    assert result["id"] == "rs_456"


def test_replay_no_encrypted_content_uses_empty_content() -> None:
    """OpenAI rejects reasoning input content, even for readable reasoning."""
    content = ContentReasoning(
        reasoning="just thinking",
        redacted=False,
        signature="rs_789",
    )
    result = responses_reasoning_from_reasoning(content)
    assert result["encrypted_content"] is None
    assert list(result["content"]) == []
    assert result["id"] == "rs_789"


# --- Round-trip test ---


def test_reasoning_round_trip_preserves_encrypted() -> None:
    """Ingest then replay preserves encrypted content; readable text kept in summary only."""
    item = ResponseReasoningItem.model_construct(
        id="rs_rt",
        type="reasoning",
        content=[{"type": "reasoning_text", "text": "readable"}],
        encrypted_content="ENCRYPTED",
        summary=[],
    )
    content = reasoning_from_responses_reasoning(item)
    # Readable text stored in summary for display
    assert content.summary == "readable"
    assert content.redacted is True
    # On replay, only encrypted_content is sent (API rejects content + encrypted_content)
    replayed = responses_reasoning_from_reasoning(content)
    assert replayed["encrypted_content"] == "ENCRYPTED"
    assert list(replayed["content"]) == []
    assert list(replayed["summary"]) == []
    assert replayed["id"] == "rs_rt"


def test_reasoning_round_trip_content_encrypted_and_summary() -> None:
    """Replay restores encrypted content and summary, but leaves content empty."""
    item = ResponseReasoningItem.model_construct(
        id="rs_rt_all",
        type="reasoning",
        content=[{"type": "reasoning_text", "text": "raw cot thinking"}],
        encrypted_content="ENCRYPTED_BLOB",
        summary=[{"type": "summary_text", "text": "API summary"}],
    )
    content = reasoning_from_responses_reasoning(item)
    assert content.reasoning == "raw cot thinking"
    assert content.summary == "API summary"
    assert content.redacted is False
    assert content.internal == {"reasoning_encrypted_content": "ENCRYPTED_BLOB"}

    replayed = responses_reasoning_from_reasoning(content)
    assert replayed["encrypted_content"] == "ENCRYPTED_BLOB"
    assert list(replayed["content"]) == []
    replayed_summary = list(replayed["summary"])
    assert len(replayed_summary) == 1
    assert replayed_summary[0]["text"] == "API summary"
    assert replayed["id"] == "rs_rt_all"


def _mcp_call(error: McpToolCallError | None) -> McpCall:
    return McpCall(
        id="mcp_1",
        type="mcp_call",
        name="get_weather",
        server_label="weather",
        arguments='{"city": "Paris"}',
        output=None,
        error=error,
    )


def test_mcp_call_error_round_trip() -> None:
    """In openai 3.1.0, `McpCall.error` changed from a string to a structured union."""
    cases: list[tuple[McpToolCallError | None, str | None]] = [
        (
            McpProtocolError(
                type="mcp_protocol_error", code=-32000, message="tool not found"
            ),
            "tool not found (-32000)",
        ),
        (
            HTTPError(type="http_error", code=503, message="upstream unavailable"),
            "upstream unavailable (503)",
        ),
        (
            McpToolExecutionError(
                type="mcp_tool_execution_error",
                content=[{"type": "text", "text": "boom"}],
            ),
            to_json_str_safe([{"type": "text", "text": "boom"}]),
        ),
        # string content passes through unquoted so replay round trips are idempotent
        (
            McpToolExecutionError(type="mcp_tool_execution_error", content="boom"),
            "boom",
        ),
        (None, None),
    ]
    for error, expected in cases:
        content = mcp_call_to_tool_use(_mcp_call(error))
        assert content.error == expected

        param = tool_use_to_mcp_call_param(content)
        revalidated = McpCall.model_validate(param)
        if expected is None:
            assert revalidated.error is None
        else:
            # the original variant isn't recoverable from the display string
            assert isinstance(revalidated.error, McpToolExecutionError)
            assert revalidated.error.content == expected

        # a second conversion pass must not compound quoting
        assert mcp_call_to_tool_use(revalidated).error == expected
