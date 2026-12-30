"""Tests for Google GenAI model API conversion functions."""

import base64
import logging
from unittest.mock import MagicMock

import pytest
from google.genai.types import (
    Blob,
    Candidate,
    CodeExecutionResult,
    Content,
    ContentDict,
    ExecutableCode,
    FileData,
    FinishReason,
    FunctionCall,
    FunctionResponse,
    GenerateContentResponse,
    GenerateContentResponseUsageMetadata,
    Language,
    Outcome,
    Part,
    ToolResponse,
    ToolType,
)
from google.genai.types import ToolCall as GoogleToolCall
from test_helpers.utils import skip_if_no_mcp_package

from inspect_ai._util.content import (
    Content as InspectContent,
)
from inspect_ai._util.content import (
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai.agent._bridge._errors import BridgePolicyError
from inspect_ai.agent._bridge.google_api_impl import (
    gemini_response_from_output,
    messages_from_google_contents,
)
from inspect_ai.agent._bridge.util import _check_provider_owned_content
from inspect_ai.model import (
    CompactionEdit,
    _google_parts,
    get_model,
    messages_from_google,
    model_output_from_google,
)
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._compaction.edit import TOOL_RESULT_REMOVED
from inspect_ai.model._google_parts import (
    InlineMediaPart,
    ServerToolCallPart,
    ServerToolResponsePart,
    parts_to_inspect_content,
    place_signatures,
)
from inspect_ai.model._model_output import ChatCompletionChoice, ModelOutput
from inspect_ai.model._providers.google import (
    completion_choice_from_candidate,
)
from inspect_ai.model._providers.google import (
    content as google_content,
)


async def test_messages_from_google_basic() -> None:
    """Test basic Content list conversion to ChatMessage list."""
    contents = [
        Content(
            role="user",
            parts=[Part(text="Hello, how are you?")],
        ),
        Content(
            role="model",
            parts=[Part(text="I'm doing well, thank you!")],
        ),
    ]

    result = await messages_from_google(contents)

    assert len(result) == 2
    assert isinstance(result[0], ChatMessageUser)
    assert isinstance(result[0].content, list)
    assert len(result[0].content) == 1
    assert isinstance(result[0].content[0], ContentText)
    assert result[0].content[0].text == "Hello, how are you?"
    assert isinstance(result[1], ChatMessageAssistant)
    assert isinstance(result[1].content, list)
    assert len(result[1].content) == 1
    assert isinstance(result[1].content[0], ContentText)
    assert result[1].content[0].text == "I'm doing well, thank you!"


async def test_messages_from_google_with_system_instruction() -> None:
    """Test conversion with system instruction."""
    contents = [
        Content(
            role="user",
            parts=[Part(text="What is 2+2?")],
        ),
    ]

    result = await messages_from_google(
        contents, system_instruction="You are a helpful math tutor."
    )

    assert len(result) == 2
    assert isinstance(result[0], ChatMessageSystem)
    assert result[0].content == "You are a helpful math tutor."
    assert isinstance(result[1], ChatMessageUser)


async def test_messages_from_google_with_tool_calls() -> None:
    """Test Content with function calls conversion."""
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="Let me check the weather."),
                Part(
                    function_call=FunctionCall(
                        name="get_weather",
                        args={"location": "San Francisco"},
                    )
                ),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    assert len(result) == 1
    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    assert isinstance(message.content[0], ContentText)
    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].function == "get_weather"
    assert message.tool_calls[0].arguments == {"location": "San Francisco"}


async def test_messages_from_google_with_tool_response() -> None:
    """Test Content with function response conversion (tool message)."""
    contents = [
        Content(
            role="user",
            parts=[
                Part(
                    function_response=FunctionResponse(
                        name="get_weather",
                        response={"content": "Sunny, 72°F"},
                    )
                ),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    assert len(result) == 1
    message = result[0]
    assert isinstance(message, ChatMessageTool)
    assert message.function == "get_weather"
    assert "Sunny" in message.content


@pytest.mark.parametrize(
    "response",
    [
        {"output": "Sunny, 72°F"},
        {"result": "Sunny, 72°F"},
        {"content": "Sunny, 72°F", "safety_acknowledgement": "true"},
    ],
)
async def test_messages_from_google_tool_response_keys(
    response: dict[str, object],
) -> None:
    contents = [
        Content(
            role="user",
            parts=[
                Part(
                    function_response=FunctionResponse(
                        name="get_weather", response=response
                    )
                )
            ],
        ),
    ]

    (message,) = await messages_from_google(contents)

    assert isinstance(message, ChatMessageTool)
    assert message.content == "Sunny, 72°F"
    assert message.error is None


async def test_messages_from_google_tool_response_error() -> None:
    contents = [
        Content(
            role="user",
            parts=[
                Part(
                    function_response=FunctionResponse(
                        name="get_weather", response={"error": "City not found"}
                    )
                )
            ],
        ),
    ]

    (message,) = await messages_from_google(contents)

    assert isinstance(message, ChatMessageTool)
    assert message.content == "City not found"
    assert message.error is not None
    assert message.error.message == "City not found"


@pytest.mark.parametrize(
    "response,content,error",
    [
        ({"output": "42", "error": None}, "42", None),
        ({"output": "42", "error": ""}, "42", None),
        ({"result": 42, "error": False}, "42", None),
        ({"output": "ok", "error": {}}, "ok", None),
        ({"error": []}, '{"error": []}', None),
        ({"result": {"temp": 72, "ok": True}}, '{"temp": 72, "ok": true}', None),
        ({"result": [1, 2]}, "[1, 2]", None),
        ({"error": {"code": 404}}, '{"code": 404}', '{"code": 404}'),
        ({"data": {"ok": True}}, '{"data": {"ok": true}}', None),
    ],
)
async def test_messages_from_google_tool_response_values(
    response: dict[str, object], content: str, error: str | None
) -> None:
    contents = [
        Content(
            role="user",
            parts=[
                Part(
                    function_response=FunctionResponse(
                        name="get_weather", response=response
                    )
                )
            ],
        ),
    ]

    (message,) = await messages_from_google(contents)

    assert isinstance(message, ChatMessageTool)
    assert message.content == content
    assert (message.error.message if message.error else None) == error


@skip_if_no_mcp_package
async def test_messages_from_google_mcp_response() -> None:
    from mcp.types import CallToolResult, TextContent

    response = FunctionResponse.from_mcp_response(
        name="lookup",
        response=CallToolResult(content=[TextContent(type="text", text="42")]),
    )
    contents = [Content(role="user", parts=[Part(function_response=response)])]

    (message,) = await messages_from_google(contents)

    assert isinstance(message, ChatMessageTool)
    assert message.content == '[{"type": "text", "text": "42"}]'
    assert message.error is None


async def test_messages_from_google_with_reasoning() -> None:
    """Test Content with thought parts (reasoning) conversion."""
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="Let me think about this...", thought=True),
                Part(text="The answer is 42."),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    assert len(result) == 1
    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 2

    # Check reasoning content
    assert isinstance(message.content[0], ContentReasoning)
    assert message.content[0].reasoning == "Let me think about this..."
    assert message.content[0].redacted is False

    # Check text content
    assert isinstance(message.content[1], ContentText)
    assert message.content[1].text == "The answer is 42."


async def test_messages_from_google_dict_input() -> None:
    """Test conversion from dict representation of Content."""
    contents: list[ContentDict] = [
        {
            "role": "user",
            "parts": [{"text": "Hello from dict"}],
        },
    ]

    result = await messages_from_google(contents)

    assert len(result) == 1
    assert isinstance(result[0], ChatMessageUser)
    assert isinstance(result[0].content, list)
    assert len(result[0].content) == 1
    assert isinstance(result[0].content[0], ContentText)
    assert result[0].content[0].text == "Hello from dict"


async def test_model_output_from_google_basic() -> None:
    """Test basic GenerateContentResponse conversion to ModelOutput."""
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[Part(text="This is a test response.")],
                ),
                finish_reason=FinishReason.STOP,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=10,
            candidates_token_count=20,
            total_token_count=30,
        ),
        model_version="gemini-2.0-flash-exp",
        response_id="g-convert-response",
    )

    result = await model_output_from_google(response)

    assert isinstance(result, ModelOutput)
    assert result.model == "gemini-2.0-flash-exp"
    assert len(result.choices) == 1
    assert isinstance(result.choices[0].message, ChatMessageAssistant)
    assert result.choices[0].stop_reason == "stop"
    assert result.usage is not None
    assert result.usage.input_tokens == 10
    assert result.usage.output_tokens == 20
    assert result.usage.total_tokens == 30
    assert result.response_id == "g-convert-response"


async def test_model_output_from_google_with_tool_calls() -> None:
    """Test GenerateContentResponse with tool calls conversion."""
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[
                        Part(
                            function_call=FunctionCall(
                                name="search",
                                args={"query": "AI news"},
                            )
                        )
                    ],
                ),
                finish_reason=FinishReason.STOP,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=15,
            candidates_token_count=25,
            total_token_count=40,
        ),
        model_version="gemini-2.0-flash-exp",
    )

    result = await model_output_from_google(response)

    assert isinstance(result, ModelOutput)
    message = result.choices[0].message
    assert isinstance(message, ChatMessageAssistant)
    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].function == "search"


async def test_model_output_from_google_with_reasoning() -> None:
    """Test GenerateContentResponse with reasoning (thought parts) conversion."""
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[
                        Part(text="Analyzing the problem...", thought=True),
                        Part(text="The solution is X."),
                    ],
                ),
                finish_reason=FinishReason.STOP,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=50,
            candidates_token_count=150,
            total_token_count=200,
        ),
        model_version="gemini-2.0-flash-thinking-exp",
    )

    result = await model_output_from_google(response)

    assert isinstance(result, ModelOutput)
    message = result.choices[0].message
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)

    # Should have both reasoning and text content
    has_reasoning = any(isinstance(c, ContentReasoning) for c in message.content)
    has_text = any(isinstance(c, ContentText) for c in message.content)
    assert has_reasoning
    assert has_text


async def test_model_output_from_google_with_cached_content() -> None:
    """Check cached content is surfaced as `input_tokens_cache_read`.

    Gemini returns `cached_content_token_count` when implicit or explicit
    context caching applies. That count must be surfaced as
    `input_tokens_cache_read` and excluded from `input_tokens`, matching the
    convention used by the OpenAI and Anthropic providers.
    """
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[Part(text="cached reply")],
                ),
                finish_reason=FinishReason.STOP,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=1000,
            cached_content_token_count=800,
            candidates_token_count=25,
            total_token_count=1025,
        ),
        model_version="gemini-2.5-pro",
    )

    result = await model_output_from_google(response)

    assert result.usage is not None
    # prompt_token_count (1000) includes the cached portion; fresh input is 200
    assert result.usage.input_tokens == 200
    assert result.usage.input_tokens_cache_read == 800
    assert result.usage.output_tokens == 25
    assert result.usage.total_tokens == 1025


async def test_model_output_from_google_without_cached_content() -> None:
    """Check `input_tokens_cache_read` stays None when no caching occurred.

    When no caching occurred, `input_tokens_cache_read` stays None so the
    field doesn't appear in serialized usage for non-caching models.
    """
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[Part(text="fresh")],
                ),
                finish_reason=FinishReason.STOP,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=100,
            candidates_token_count=10,
            total_token_count=110,
        ),
        model_version="gemini-2.5-flash",
    )

    result = await model_output_from_google(response)

    assert result.usage is not None
    assert result.usage.input_tokens == 100
    assert result.usage.input_tokens_cache_read is None


async def test_model_output_from_google_dict_input() -> None:
    """Test conversion from dict representation of GenerateContentResponse."""
    response_dict = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "Dict test response"}],
                },
                "finish_reason": "STOP",
                "index": 0,
            }
        ],
        "usage_metadata": {
            "prompt_token_count": 5,
            "candidates_token_count": 10,
            "total_token_count": 15,
        },
        "model_version": "gemini-2.0-flash-exp",
    }

    result = await model_output_from_google(response_dict)

    assert isinstance(result, ModelOutput)
    assert result.model == "gemini-2.0-flash-exp"
    message = result.choices[0].message
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    assert isinstance(message.content[0], ContentText)


async def test_model_output_from_google_max_tokens_stop_reason() -> None:
    """Test GenerateContentResponse with max_tokens finish reason."""
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[Part(text="This response was cut off")],
                ),
                finish_reason=FinishReason.MAX_TOKENS,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=10,
            candidates_token_count=100,
            total_token_count=110,
        ),
        model_version="gemini-2.0-flash-exp",
    )

    result = await model_output_from_google(response)

    assert isinstance(result, ModelOutput)
    assert result.choices[0].stop_reason == "max_tokens"


async def test_model_output_from_google_model_override() -> None:
    """Test model name override parameter."""
    response = GenerateContentResponse(
        candidates=[
            Candidate(
                content=Content(
                    role="model",
                    parts=[Part(text="Test")],
                ),
                finish_reason=FinishReason.STOP,
                index=0,
            )
        ],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=5,
            candidates_token_count=5,
            total_token_count=10,
        ),
        model_version="gemini-2.0-flash-exp",
    )

    result = await model_output_from_google(response, model="custom-model-name")

    assert isinstance(result, ModelOutput)
    assert result.model == "custom-model-name"


async def test_messages_from_google_with_model_tag() -> None:
    """Test that model parameter is passed to assistant messages."""
    contents = [
        Content(
            role="model",
            parts=[Part(text="Response")],
        ),
    ]

    result = await messages_from_google(contents, model="gemini-2.0-flash-exp")

    assert len(result) == 1
    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert message.model == "gemini-2.0-flash-exp"


async def test_messages_from_google_mixed_content() -> None:
    """Test Content with mixed content types."""
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="First text."),
                Part(
                    function_call=FunctionCall(
                        name="tool1",
                        args={"param": "value"},
                    )
                ),
                Part(text="Second text."),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    assert len(result) == 1
    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 2

    # Verify text content in order (tool call should be in tool_calls)
    assert isinstance(message.content[0], ContentText)
    assert message.content[0].text == "First text."
    assert isinstance(message.content[1], ContentText)
    assert message.content[1].text == "Second text."

    # Verify tool call is stored separately
    assert message.tool_calls is not None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].function == "tool1"


async def test_messages_from_google_with_role_tool() -> None:
    """Test Content with role='tool' (official SDK pattern for function responses)."""
    contents = [
        Content(
            role="tool",
            parts=[
                Part(
                    function_response=FunctionResponse(
                        name="get_weather",
                        response={"content": "Sunny, 75°F"},
                    )
                ),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    assert len(result) == 1
    message = result[0]
    assert isinstance(message, ChatMessageTool)
    assert message.function == "get_weather"
    assert "Sunny" in message.content


async def test_messages_from_google_mixed_user_content() -> None:
    """Test user Content with BOTH text and function response (mixed parts)."""
    contents = [
        Content(
            role="user",
            parts=[
                Part(text="Here's the context before calling the tool."),
                Part(
                    function_response=FunctionResponse(
                        name="search",
                        response={"results": ["result1", "result2"]},
                    )
                ),
                Part(text="And here's my follow-up question."),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    # Should produce 3 messages: user text, tool response, user text
    assert len(result) == 3

    # First message: user text before tool response
    assert isinstance(result[0], ChatMessageUser)
    assert isinstance(result[0].content, list)
    assert len(result[0].content) == 1
    assert isinstance(result[0].content[0], ContentText)
    assert "before calling" in result[0].content[0].text

    # Second message: tool response
    assert isinstance(result[1], ChatMessageTool)
    assert result[1].function == "search"
    assert "results" in result[1].content

    # Third message: user text after tool response
    assert isinstance(result[2], ChatMessageUser)
    assert isinstance(result[2].content, list)
    assert len(result[2].content) == 1
    assert isinstance(result[2].content[0], ContentText)
    assert "follow-up" in result[2].content[0].text


async def test_messages_from_google_multiple_tool_responses_in_user() -> None:
    """Test user Content with multiple function responses interleaved with text."""
    contents = [
        Content(
            role="user",
            parts=[
                Part(text="First query"),
                Part(
                    function_response=FunctionResponse(
                        name="tool1",
                        response={"data": "response1"},
                    )
                ),
                Part(text="Second query"),
                Part(
                    function_response=FunctionResponse(
                        name="tool2",
                        response={"data": "response2"},
                    )
                ),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    # Should produce 4 messages: user, tool, user, tool
    assert len(result) == 4
    assert isinstance(result[0], ChatMessageUser)
    assert isinstance(result[1], ChatMessageTool)
    assert result[1].function == "tool1"
    assert isinstance(result[2], ChatMessageUser)
    assert isinstance(result[3], ChatMessageTool)
    assert result[3].function == "tool2"


async def test_messages_from_google_inline_image_binary_bytes() -> None:
    """Test inline_data image with binary bytes converts to a base64 data URI."""
    contents = [
        Content(
            role="model",
            parts=[
                Part(
                    inline_data=Blob(
                        mime_type="image/png",
                        data=b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                        b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00",
                    )
                )
            ],
        ),
    ]

    result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    image = message.content[0]
    assert isinstance(image, ContentImage)
    assert (
        image.image == "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAAA="
    )


async def test_messages_from_google_inline_image_mime_type_verbatim() -> None:
    """Test inline_data data URI uses the MIME type the response provides."""
    contents = [
        Content(
            role="model",
            parts=[
                Part(
                    inline_data=Blob(
                        mime_type="image/webp",
                        data=b"RIFF\x24\x00\x00\x00WEBPVP8 \r\n\xff\xd8",
                    )
                )
            ],
        ),
    ]

    result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    image = message.content[0]
    assert isinstance(image, ContentImage)
    assert image.image == "data:image/webp;base64,UklGRiQAAABXRUJQVlA4IA0K/9g="


async def test_messages_from_google_inline_data_without_mime_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test inline_data without a mime_type is skipped rather than defaulted.

    Bytes the response does not label must not be assumed to be PNG, so the part
    is dropped with a warning instead of being wrapped in a ContentImage.
    """
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="Here is the image:"),
                Part(inline_data=Blob(data=b"\x89PNG\r\n\x1a\n")),
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._google_convert"):
        result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    assert isinstance(message.content[0], ContentText)
    assert message.content[0].text == "Here is the image:"

    assert any(
        "without a MIME type" in record.getMessage() for record in caplog.records
    )


async def test_messages_from_google_inline_audio_mapped() -> None:
    """Test inline_data audio is mapped to ContentAudio like the streaming path.

    The streaming converter in `_providers/google.py` turns inline wav/mp3 bytes
    into a data-URI `ContentAudio`; the convert path must agree for the same
    response, otherwise a caller that reconstructs messages from a Google
    response sees different content than a streaming caller.
    """
    contents = [
        Content(
            role="model",
            parts=[
                Part(
                    inline_data=Blob(
                        mime_type="audio/wav",
                        data=b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00",
                    )
                ),
                Part(
                    inline_data=Blob(
                        mime_type="audio/mp3",
                        data=b"\xff\xfb\x90D\x00\x00\x00\x00\x00\x00",
                    )
                ),
                Part(
                    inline_data=Blob(
                        mime_type="audio/mpeg",
                        data=b"ID3data",
                    )
                ),
            ],
        ),
    ]

    result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 3
    wav = message.content[0]
    assert isinstance(wav, ContentAudio)
    assert wav.format == "wav"
    assert wav.audio == "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAA="
    mp3 = message.content[1]
    assert isinstance(mp3, ContentAudio)
    assert mp3.format == "mp3"
    assert mp3.audio == "data:audio/mp3;base64,//uQRAAAAAAAAA=="
    mpeg = message.content[2]
    assert isinstance(mpeg, ContentAudio)
    assert mpeg.format == "mp3"
    assert mpeg.audio == "data:audio/mpeg;base64,SUQzZGF0YQ=="


async def test_messages_from_google_inline_audio_unsupported_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test inline audio without a representable format is skipped with a warning.

    ContentAudio only carries wav and mp3, so other audio subtypes must be
    dropped rather than mislabelled, matching the streaming converter.
    """
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="Here is the audio:"),
                Part(
                    inline_data=Blob(
                        mime_type="audio/ogg",
                        data=b"OggS\x00\x02\x00\x00\x00\x00\x00\x00",
                    )
                ),
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._google_convert"):
        result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    assert isinstance(message.content[0], ContentText)
    assert message.content[0].text == "Here is the audio:"

    assert any(
        "Unsupported audio MIME type" in record.getMessage()
        for record in caplog.records
    )


async def test_messages_from_google_inline_data_non_image_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test non-image, non-audio inline_data is skipped with a warning.

    The convert path only builds ContentImage for image bytes and ContentAudio
    for wav/mp3, so inline data with any other MIME type must be dropped with
    a warning rather than mis-typed.
    """
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="Here is the document:"),
                Part(
                    inline_data=Blob(
                        mime_type="application/pdf",
                        data=b"%PDF-1.4\n%fake\n",
                    )
                ),
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._google_convert"):
        result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    assert isinstance(message.content[0], ContentText)
    assert message.content[0].text == "Here is the document:"

    assert any("application/pdf" in record.getMessage() for record in caplog.records)


_SIGNATURE = b"\xfb\xff\xfesignature"
_SIGNED = base64.b64encode(_SIGNATURE).decode()
_CALL = FunctionCall(id="call-1", name="bash", args={"cmd": "ls"})


def _reasoning(summary: str | None = None) -> ContentReasoning:
    return ContentReasoning(reasoning=_SIGNED, summary=summary, redacted=True)


# parts, the content every converter reads them as, and the functions called
_MODEL_TURNS: dict[str, tuple[list[Part], list[InspectContent], list[str]]] = {
    "thought, draft image, signed image": (
        [
            Part(text="hmm", thought=True),
            Part(inline_data=Blob(mime_type="image/png", data=b"PNG"), thought=True),
            Part(
                inline_data=Blob(mime_type="image/png", data=b"\xfb\xffPNG"),
                thought_signature=_SIGNATURE,
            ),
        ],
        [
            ContentReasoning(reasoning="hmm"),
            ContentImage(image="data:image/png;base64,UE5H"),
            _reasoning(),
            ContentImage(image="data:image/png;base64,+/9QTkc="),
        ],
        [],
    ),
    "thought, signed text": (
        [
            Part(text="hmm", thought=True),
            Part(text="hi", thought_signature=_SIGNATURE),
        ],
        [_reasoning("hmm"), ContentText(text="hi")],
        [],
    ),
    "signed image": (
        [
            Part(
                inline_data=Blob(mime_type="image/png", data=b"\xfb\xffPNG"),
                thought_signature=_SIGNATURE,
            )
        ],
        [_reasoning(), ContentImage(image="data:image/png;base64,+/9QTkc=")],
        [],
    ),
    "thought, unsigned image, signed text": (
        [
            Part(text="hmm", thought=True),
            Part(inline_data=Blob(mime_type="image/png", data=b"PNG")),
            Part(text="hi", thought_signature=_SIGNATURE),
        ],
        [
            ContentReasoning(reasoning="hmm"),
            ContentImage(image="data:image/png;base64,UE5H"),
            _reasoning(),
            ContentText(text="hi"),
        ],
        [],
    ),
    "thought, signed call": (
        [
            Part(text="hmm", thought=True),
            Part(function_call=_CALL, thought_signature=_SIGNATURE),
        ],
        [ContentReasoning(reasoning="hmm"), _reasoning()],
        ["bash"],
    ),
    "code execution": (
        [
            Part(
                executable_code=ExecutableCode(code="1+1", language=Language.PYTHON),
                thought_signature=_SIGNATURE,
            ),
            Part(
                code_execution_result=CodeExecutionResult(
                    outcome=Outcome.OUTCOME_OK, output="2"
                )
            ),
        ],
        [
            ContentToolUse(
                tool_type="code_execution",
                id="",
                name="PYTHON",
                arguments="1+1",
                result="2",
            )
        ],
        [],
    ),
    "web search": (
        [
            Part(
                tool_call=GoogleToolCall(
                    id="s1",
                    tool_type=ToolType.GOOGLE_SEARCH_WEB,
                    args={"queries": ["x"]},
                ),
                thought_signature=_SIGNATURE,
            ),
            Part(
                tool_response=ToolResponse(
                    id="s1",
                    tool_type=ToolType.GOOGLE_SEARCH_WEB,
                    response={"answer": "y"},
                )
            ),
        ],
        [
            ContentToolUse(
                tool_type="web_search",
                id="s1",
                name="GOOGLE_SEARCH_WEB",
                arguments='{"queries": ["x"]}',
                result='{"answer": "y"}',
            )
        ],
        [],
    ),
}


async def _read_model_turn(reader: str, parts: list[Part]) -> ChatMessageAssistant:
    content = Content(role="model", parts=parts)
    if reader == "provider":
        return completion_choice_from_candidate(
            "gemini-3-pro-preview", Candidate(content=content)
        ).message
    if reader == "convert":
        messages = await messages_from_google([content])
    else:
        wire = content.model_dump(
            mode="json", exclude_none=True, by_alias=reader == "bridge camelCase"
        )
        messages = messages_from_google_contents([wire], None)
    message = messages[-1]
    assert isinstance(message, ChatMessageAssistant)
    return message


@pytest.mark.parametrize("turn", _MODEL_TURNS)
@pytest.mark.parametrize(
    "reader", ["provider", "convert", "bridge camelCase", "bridge snake_case"]
)
async def test_every_converter_reads_a_model_turn_alike(reader: str, turn: str) -> None:
    parts, expected, functions = _MODEL_TURNS[turn]

    message = await _read_model_turn(reader, parts)

    assert isinstance(message.content, list)
    read = [c.model_copy(update={"internal": None}) for c in message.content]
    assert read == expected
    assert [call.function for call in message.tool_calls or []] == functions
    if message.tool_calls and reader in ("provider", "convert"):
        assert message.tool_calls[0].id == "call-1"

    replayed = (await google_content(MagicMock(), message)).parts or []
    signatures = [p.thought_signature for p in replayed if p.thought_signature]
    if turn == "thought, unsigned image, signed text":
        assert signatures.pop(0) == b"skip_thought_signature_validator"
    assert signatures == [_SIGNATURE]


async def test_only_the_bridge_skips_audio(caplog: pytest.LogCaptureFixture) -> None:
    """Replaying it would upload a file for the bridge's client."""
    audio = Part(inline_data=Blob(mime_type="audio/wav", data=b"RIFF"))
    for reader in ("provider", "convert"):
        assert (await _read_model_turn(reader, [audio])).content == [
            ContentAudio(audio="data:audio/wav;base64,UklGRg==", format="wav")
        ]
    assert caplog.text == ""

    for role in ("user", "model"):
        caplog.clear()
        wire = Content(role=role, parts=[audio]).model_dump(
            mode="json", exclude_none=True, by_alias=True
        )
        assert messages_from_google_contents([wire], None) == []
        assert "doesn't pass 'audio/wav' content" in caplog.text


def _search(search_id: str) -> tuple[Part, Part]:
    call = GoogleToolCall(id=search_id, tool_type=ToolType.GOOGLE_SEARCH_WEB, args={})
    response = ToolResponse(
        id=search_id, tool_type=ToolType.GOOGLE_SEARCH_WEB, response={"r": search_id}
    )
    return (
        Part(tool_call=call, thought_signature=_SIGNATURE),
        Part(tool_response=response, thought_signature=_SIGNATURE),
    )


_CODE = Part(
    executable_code=ExecutableCode(code="1+1", language=Language.PYTHON),
    thought_signature=_SIGNATURE,
)
_CODE_RESULT = Part(
    code_execution_result=CodeExecutionResult(outcome=Outcome.OUTCOME_OK, output="2")
)

# the chunks of a streamed turn, and the results of its server tool calls
_STREAMED_TURNS: dict[str, tuple[list[list[Part]], list[str]]] = {
    "code": ([[_CODE], [_CODE_RESULT], [Part(text="2")]], ["2"]),
    "search beside a function call": (
        [
            [Part(text="Searching.")],
            [_search("a")[0], Part(function_call=_CALL)],
            [_search("a")[1]],
        ],
        ['{"r": "a"}'],
    ),
    "parallel searches": (
        [
            [_search("a")[0]],
            [_search("b")[0]],
            [_search("a")[1]],
            [_search("b")[1]],
        ],
        ['{"r": "a"}', '{"r": "b"}'],
    ),
    "result with the next call": (
        [[_search("a")[0]], [*_search("b"), _search("a")[1]]],
        ['{"r": "a"}', '{"r": "b"}'],
    ),
}


async def _read_history(reader: str, contents: list[Content]) -> list[ChatMessage]:
    if reader == "convert":
        return await messages_from_google(contents)
    by_alias = reader == "bridge camelCase"
    return messages_from_google_contents(
        [
            c.model_dump(mode="json", exclude_none=True, by_alias=by_alias)
            for c in contents
        ],
        None,
    )


@pytest.mark.parametrize("turn", _STREAMED_TURNS)
@pytest.mark.parametrize("reader", ["convert", "bridge camelCase", "bridge snake_case"])
async def test_streamed_turn_keeps_its_server_tool_results(
    reader: str, turn: str
) -> None:
    """The SDK's chat history has a content for each chunk of a streamed turn."""
    chunks, results = _STREAMED_TURNS[turn]
    user = Content(role="user", parts=[Part(text="Go.")])
    whole = Content(role="model", parts=[part for chunk in chunks for part in chunk])

    # a second turn like the first stays apart from it
    split = [Content(role="model", parts=chunk) for chunk in chunks]
    messages = await _read_history(reader, [user, *split, user, *split])

    unsplit = await _read_history(reader, [user, whole, user, whole])
    assert [(m.role, m.content) for m in messages] == [
        (m.role, m.content) for m in unsplit
    ]
    assert isinstance(messages[1].content, list)
    assert [
        c.result for c in messages[1].content if isinstance(c, ContentToolUse)
    ] == results


@pytest.mark.parametrize("call, result", [_search("a"), (_CODE, _CODE_RESULT)])
@pytest.mark.parametrize("same_chunk", [True, False])
@pytest.mark.parametrize("reader", ["convert", "bridge camelCase"])
async def test_streamed_turn_after_a_result_whose_call_was_cut(
    reader: str, same_chunk: bool, call: Part, result: Part
) -> None:
    cut = _search("cut")[1]
    chunks = [[cut, call], [result]] if same_chunk else [[cut], [call], [result]]
    messages = await _read_history(
        reader, [Content(role="model", parts=chunk) for chunk in chunks]
    )
    message = messages[-1]
    assert isinstance(message, ChatMessageAssistant)
    replayed = (await google_content(MagicMock(), message)).parts
    assert replayed == [call, result]


@pytest.mark.parametrize("reader", ["convert", "bridge camelCase", "bridge snake_case"])
async def test_streamed_turn_joins_the_pieces_of_a_text(reader: str) -> None:
    def text(text: str, thought: bool | None = None) -> Part:
        return Part(text=text, thought=thought)

    signature = Part(thought_signature=_SIGNATURE, part_metadata={"a": "b"})
    chunks = [
        *[text("Let me "), _CODE, _CODE_RESULT, text("Pl", True), text("an", True)],
        *[text('{"a":"he'), text('llo"}'), signature, text("Do"), text("ne")],
    ]
    unsplit = [
        *[text("Let me "), _CODE, _CODE_RESULT, text("Plan", True)],
        Part(text='{"a":"hello"}', thought_signature=_SIGNATURE),
        text("Done"),
    ]
    [message] = await _read_history(
        reader, [Content(role="model", parts=[part]) for part in chunks]
    )
    assert message.content == (await _read_model_turn(reader, unsplit)).content
    assert message.text == (await _read_model_turn("provider", unsplit)).text


def test_joining_a_streamed_turn_does_not_hide_a_malformed_text() -> None:
    call, response = _search("a")
    chunks = [
        {"role": "model", "parts": [part.model_dump(mode="json")]}
        for part in (call, response, Part(text="value="))
    ]
    malformed = {"role": "model", "parts": [{"text": 0}]}
    with pytest.raises(BridgePolicyError, match="text: input should be a string"):
        messages_from_google_contents([*chunks, malformed], None)


@pytest.mark.parametrize("reader", ["provider", "convert", "bridge camelCase"])
async def test_a_result_that_compaction_cleared_is_replayed_as_removed(
    reader: str,
) -> None:
    call, response = _search("a")
    parts = [call, response, _CODE, _CODE_RESULT, Part(text="2")]
    message = await _read_model_turn(reader, parts)
    user = ChatMessageUser(content="Go.")
    history: list[ChatMessage] = [user, message, user]
    [_, compacted, _], _ = await CompactionEdit(keep_tool_uses=0).compact(
        get_model("mockllm/model"), history, []
    )
    assert isinstance(compacted, ChatMessageAssistant)
    [_, search_result, _, code_result, _] = replayed = (
        await google_content(MagicMock(), compacted)
    ).parts or []
    assert search_result.tool_response and code_result.code_execution_result
    assert search_result.tool_response.response == {"result": TOOL_RESULT_REMOVED}
    assert code_result.code_execution_result.output == TOOL_RESULT_REMOVED
    # the rest, such as signatures, is unchanged
    search_result.tool_response.response = {"r": "a"}
    code_result.code_execution_result.output = "2"
    assert replayed == parts


@pytest.mark.parametrize("exclude_none", [True, False])
async def test_the_bridge_ignores_null_fields(exclude_none: bool) -> None:
    """The SDK's `model_dump()` has every kind of part, all but one of them null."""
    parts = [*_search("a"), _CODE, _CODE_RESULT, Part(text="2")]
    content = Content(role="model", parts=parts)
    wire = content.model_dump(mode="json", exclude_none=exclude_none)
    [message] = messages_from_google_contents([wire], None)
    assert isinstance(message, ChatMessageAssistant)
    assert (await google_content(MagicMock(), message)).parts == parts


async def test_messages_from_google_skips_a_call_with_a_blank_name() -> None:
    """Some traces leave out a call's name."""
    parts = [
        Part(function_call=FunctionCall(name="", args={}), thought_signature=b"blank"),
        Part(function_call=_CALL, thought_signature=_SIGNATURE),
    ]
    message = await _read_model_turn("convert", parts)
    assert [call.function for call in message.tool_calls or []] == ["bash"]
    replayed = (await google_content(MagicMock(), message)).parts
    assert replayed == parts[1:]


@pytest.mark.parametrize("reader", ["convert", "bridge camelCase"])
async def test_streamed_turn_without_a_later_result_is_a_message_per_chunk(
    reader: str,
) -> None:
    contents = [
        Content(role="model", parts=[_CODE, _CODE_RESULT]),
        Content(role="model", parts=[Part(text="One")]),
        Content(role="model", parts=[Part(text="Two")]),
    ]
    assert len(await _read_history(reader, contents)) == 3


def test_pairing_searches_that_share_an_id_is_linear() -> None:
    """The bridge pairs a client's parts on the event loop all samples share."""
    comparisons = 0

    class CountedId(str):
        def __eq__(self, other: object) -> bool:
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

        __hash__ = str.__hash__

    def work(n: int) -> int:
        nonlocal comparisons
        search = "GOOGLE_SEARCH_WEB"
        calls = [
            ServerToolCallPart(
                id=CountedId("a"), tool_type=search, tool_name=None, args={}, wire={}
            )
            for _ in range(n)
        ]
        responses = [
            ServerToolResponsePart(
                id=CountedId("a"), tool_type=search, response={"r": i}, wire={}
            )
            for i in range(n)
        ]
        comparisons = 0
        content = parts_to_inspect_content([*calls, *responses]).content
        uses = [c for c in content if isinstance(c, ContentToolUse)]
        assert [use.result for use in uses] == ['{"r": 0}'] * n
        return comparisons

    small, large = work(16), work(128)
    assert small > 0
    # linear is 8x; scanning the responses for each call is 64x
    assert large <= 12 * small, (small, large)


@pytest.mark.parametrize("unsigned", [0, 1])
def test_placing_the_signatures_of_many_images_is_linear(
    unsigned: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge places a client's signatures on the event loop all samples share."""
    comparisons = 0

    class CountedHash(str):
        def __eq__(self, other: object) -> bool:
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

        __hash__ = str.__hash__

    media_hash = _google_parts._media_hash
    monkeypatch.setattr(
        _google_parts, "_media_hash", lambda media: CountedHash(media_hash(media))
    )

    def work(n: int) -> int:
        nonlocal comparisons
        parts = [
            InlineMediaPart(
                data=b"%d" % i,
                mime_type="image/png",
                thought_signature=b"%d" % i if i >= unsigned else None,
            )
            for i in range(n)
        ]
        content = parts_to_inspect_content(parts).content
        comparisons = 0
        assert place_signatures(content) == content
        return comparisons

    small, large = work(16), work(128)
    assert small > 0
    # linear is 8x; comparing each image with each signature is 64x
    assert large <= 12 * small, (small, large)


def test_streamed_turn_that_starts_a_history_follows_a_user_message() -> None:
    """Gemini rejects a history that starts with a function call."""
    chunks, _ = _STREAMED_TURNS["search beside a function call"]
    messages = messages_from_google_contents(
        [
            Content(role="model", parts=chunk).model_dump(
                mode="json", exclude_none=True
            )
            for chunk in chunks
        ],
        None,
    )
    assert [m.role for m in messages] == ["user", "assistant"]


def test_malformed_server_tool_id_in_a_streamed_turn_is_a_client_error() -> None:
    contents = [
        {"role": "model", "parts": [{"text": "Searching."}]},
        {"role": "model", "parts": [{"toolCall": {"id": ["a"]}}]},
    ]
    with pytest.raises(BridgePolicyError, match="id: input should be a string"):
        messages_from_google_contents(contents, None)


def test_streamed_turn_ends_at_a_model_role_function_response() -> None:
    """The Antigravity SDK sends function results as model contents."""
    response = FunctionResponse(name="bash", response={"output": "ok"})
    contents = [
        Content(role="model", parts=[Part(function_call=_CALL)]),
        Content(role="model", parts=[Part(function_response=response)]),
        Content(role="model", parts=[_CODE]),
        Content(role="model", parts=[_CODE_RESULT]),
    ]
    messages = messages_from_google_contents(
        [c.model_dump(mode="json", exclude_none=True) for c in contents], None
    )
    assert [m.role for m in messages[-3:]] == ["assistant", "tool", "assistant"]


async def test_a_signature_on_its_own_is_kept_only_by_messages_from_google() -> None:
    """Replaying a turn with nothing else would send Gemini a turn without parts."""
    content = Content(role="model", parts=[Part(thought_signature=_SIGNATURE)])
    signature = _reasoning()
    signature.internal = {"gemini_only": True}
    assert (await _read_model_turn("convert", content.parts or [])).content == [
        signature
    ]
    assert (await _read_model_turn("provider", content.parts or [])).content == ""
    wire = content.model_dump(mode="json", exclude_none=True)
    assert messages_from_google_contents([wire], None) == []


@pytest.mark.parametrize("reader", ["provider", "convert"])
async def test_file_data_is_converted_only_by_messages_from_google(
    reader: str, caplog: pytest.LogCaptureFixture
) -> None:
    file = FileData(mime_type="application/pdf", file_uri="gs://bucket/a.pdf")

    message = await _read_model_turn(reader, [Part(file_data=file)])

    if reader == "convert":
        assert message.content == [
            ContentDocument(document="gs://bucket/a.pdf", mime_type="application/pdf")
        ]
    else:
        # replaying the reference would fail the next request
        assert message.content == ""
        assert "Skipping file_data content" in caplog.text


async def test_every_response_with_dropped_media_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each sample's log says what its response lost."""
    for _ in range(2):
        await _read_model_turn(
            "provider", [Part(inline_data=Blob(mime_type="image/png"))]
        )
    assert caplog.text.count("content dropped") == 2


async def test_a_skipped_part_leaves_no_signature() -> None:
    file = FileData(mime_type="application/pdf", file_uri="gs://bucket/a.pdf")
    parts = [
        Part(file_data=file, thought_signature=_SIGNATURE),
        Part(text="hi"),
    ]
    message = await _read_model_turn("provider", parts)
    assert message.content == [ContentText(text="hi")]


async def test_messages_from_google_skips_a_function_call_in_a_user_turn() -> None:
    [message] = await messages_from_google(
        [Content(role="user", parts=[Part(text="hi"), Part(function_call=_CALL)])]
    )
    assert message.content == [ContentText(text="hi")]


def _code(id: str | None, n: int) -> Part:
    return Part(
        executable_code=ExecutableCode(id=id, code=f"{n}", language=Language.PYTHON)
    )


def _result(id: str | None, n: int) -> Part:
    return Part(
        code_execution_result=CodeExecutionResult(
            id=id, outcome=Outcome.OUTCOME_OK, output=f"{n}"
        )
    )


@pytest.mark.parametrize(
    ("parts", "results", "warns"),
    [
        ([_code("a", 1), _result("a", 1)], ["1"], False),
        ([_code(None, 1), _result(None, 1), _code(None, 2)], ["1", ""], False),
        (
            [_code(None, 1), _result(None, 1), _code(None, 2), _result(None, 2)],
            ["1", "2"],
            False,
        ),
        (
            [_code("a", 1), _code("b", 2), _result("a", 1), _result("b", 2)],
            ["", ""],
            True,
        ),
        ([_code("a", 1), Part(function_call=_CALL), _result("a", 1)], [""], True),
        (
            [_code("a", 1), _code(None, 2), _result("a", 1), _result(None, 2)],
            ["", ""],
            True,
        ),
        (
            [_code(None, 1), _code("b", 2), _result(None, 1), _result("b", 2)],
            ["", ""],
            True,
        ),
        (
            [_code(None, 1), _code(None, 2), _result(None, 1), _result(None, 2)],
            ["", ""],
            True,
        ),
        (
            [
                _code(None, 1),
                Part(function_call=_CALL),
                _code(None, 2),
                _result(None, 1),
                _result(None, 2),
            ],
            ["", ""],
            True,
        ),
        (
            [
                _code(None, 1),
                _code(None, 2),
                _result(None, 1),
                _code("c", 3),
                _result(None, 2),
                _result("c", 3),
            ],
            ["", "", ""],
            True,
        ),
        (
            [
                _code(None, 1),
                _code("b", 2),
                _result(None, 1),
                _code("c", 3),
                _result("b", 2),
            ],
            ["", "", ""],
            True,
        ),
        (
            [
                _code(None, 1),
                _code(None, 2),
                _result(None, 2),
                _code("c", 3),
                _result("b", 1),
            ],
            ["", "", ""],
            True,
        ),
        (
            [
                _code(None, 1),
                _code("b", 2),
                _result(None, 1),
                _code(None, 3),
                _result("c", 3),
                _result(None, 2),
            ],
            ["", "", ""],
            True,
        ),
        (
            [_code("a", 1), _code(None, 2), _result(None, 2), _result("a", 1)],
            ["", "2"],
            True,
        ),
        (
            [_code(None, 1), _code("b", 2), _result(None, 2), _result("a", 1)],
            ["", "2"],
            True,
        ),
        (
            [_code("a", 1), _result("a", 1), _code(None, 2), _result("a", 1)],
            ["1", ""],
            True,
        ),
        ([_code(None, 1), _result("b", 2), _code("b", 2)], ["", ""], True),
        (
            [_code(None, 1), _result("b", 2), _result(None, 1), _code("b", 2)],
            ["", ""],
            True,
        ),
        (
            [_code(None, 1), _result(None, 1), _result("b", 2), _code("b", 2)],
            ["1", ""],
            True,
        ),
        ([_code("a", 1), _result("b", 2)], [""], True),
        ([_code("a", 1), _result(None, 1), _code(None, 2)], ["1", ""], False),
        ([_result(None, 0), _code(None, 1), _result(None, 1)], ["1"], True),
        ([_result("a", 0), _code("a", 1), _result(None, 1)], ["1"], True),
    ],
    ids=[
        "one",
        "without ids",
        "one after another without ids",
        "parallel",
        "beside a call",
        "parallel, second without an id",
        "parallel, first without an id",
        "parallel without ids",
        "parallel without ids, beside a call",
        "parallel without ids, another run before the last result",
        "a later result names the run, in an unfinished turn",
        "a later result names no run, in an unfinished turn",
        "parallel, results out of order",
        "a later result names another run",
        "a later result names a run without an id",
        "result names another run",
        "result names a later run",
        "result names a later run, before another result",
        "result names a later run, after another result",
        "result with an unknown id",
        "result without an id",
        "after a stray result",
        "after a stray result with its id",
    ],
)
@pytest.mark.parametrize("reader", ["provider", "convert", "bridge camelCase"])
async def test_a_code_result_is_kept_only_directly_after_its_code(
    reader: str,
    parts: list[Part],
    results: list[str],
    warns: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    message = await _read_model_turn(reader, parts)
    assert [c.result for c in message.content if isinstance(c, ContentToolUse)] == (
        results
    )
    assert ("Skipping a Gemini server tool result" in caplog.text) == warns


async def test_a_code_result_stays_when_an_earlier_one_was_left_out() -> None:
    """The bridge's client gets the parallel runs without their results."""
    parallel = [_code(None, 1), _code(None, 2), _result(None, 1), _result(None, 2)]
    later = [_code(None, 3), _result(None, 3)]
    message = await _read_model_turn("provider", [*parallel, *later])
    output = ModelOutput(choices=[ChatCompletionChoice(message=message)])
    wire = gemini_response_from_output(output, "model")["candidates"][0]["content"]
    echoed = messages_from_google_contents([wire], None)[-1]
    for read in (message, echoed):
        uses = [c for c in read.content if isinstance(c, ContentToolUse)]
        assert [use.result for use in uses] == ["", "", "3"]


async def test_a_search_has_the_first_response_after_it_with_its_id() -> None:
    def response(id: str, result: str) -> Part:
        return Part(tool_response=ToolResponse(id=id, response={"r": result}))

    parts = [
        response("a", "before"),
        response("b", "before"),
        _search("a")[0],
        _search("b")[0],
        response("a", "a"),
        response("a", "later"),
    ]
    message = await _read_model_turn("provider", parts)
    uses = [c for c in message.content if isinstance(c, ContentToolUse)]
    assert [use.result for use in uses] == ['{"r": "a"}', "{}"]


@pytest.mark.parametrize("tool_type", [None, ToolType.TOOL_TYPE_UNSPECIFIED])
@pytest.mark.parametrize("reader", ["provider", "convert", "bridge camelCase"])
async def test_a_search_response_without_a_type_is_kept(
    reader: str, tool_type: ToolType | None
) -> None:
    call, _ = _search("a")
    response = Part(
        tool_response=ToolResponse(id="a", tool_type=tool_type, response={"r": "a"}),
        thought_signature=b"response",
    )
    message = await _read_model_turn(reader, [call, response])
    replayed = (await google_content(MagicMock(), message)).parts
    assert replayed == [call, response]


async def test_a_response_filter_can_edit_the_text_beside_searches_without_ids() -> (
    None
):
    calls, responses = [], []
    for n in range(2):
        call = GoogleToolCall(tool_type=ToolType.GOOGLE_SEARCH_WEB, args={})
        response = ToolResponse(tool_type=ToolType.GOOGLE_SEARCH_WEB, response={"r": n})
        calls.append(Part(tool_call=call, thought_signature=_SIGNATURE))
        responses.append(Part(tool_response=response))
    message = await _read_model_turn(
        "provider", [*calls, *responses, Part(text="Answer")]
    )
    assert isinstance(message.content, list)
    edited = message.model_copy(
        update={"content": [*message.content[:-1], ContentText(text="Edited")]}
    )
    _check_provider_owned_content(
        ModelOutput(choices=[ChatCompletionChoice(message=message)]),
        ModelOutput(choices=[ChatCompletionChoice(message=edited)]),
    )


async def test_messages_from_google_pairs_a_result_with_its_call() -> None:
    response = FunctionResponse(id="call-1", name="bash", response={"output": "ok"})
    assistant, result = await messages_from_google(
        [
            Content(role="model", parts=[Part(function_call=_CALL)]),
            Content(role="user", parts=[Part(function_response=response)]),
        ]
    )
    assert isinstance(assistant, ChatMessageAssistant) and assistant.tool_calls
    assert isinstance(result, ChatMessageTool)
    assert result.tool_call_id == assistant.tool_calls[0].id == "call-1"
