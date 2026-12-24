"""Tests for Google GenAI model API conversion functions."""

import base64
import logging
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai.types import (
    Blob,
    Candidate,
    CodeExecutionResult,
    Content,
    ContentDict,
    DocumentMetadata,
    ExecutableCode,
    File,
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
from inspect_ai.model import (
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
from inspect_ai.model._google_parts import join_split_server_tools
from inspect_ai.model._model import collapse_consecutive_assistant_messages
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers.google import (
    completion_choice_from_candidate,
)
from inspect_ai.model._providers.google import (
    content as google_content,
)
from inspect_ai.tool import ToolCall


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

    # the response comes first, as models need it right after its call
    tool, user = result
    assert isinstance(tool, ChatMessageTool)
    assert tool.function == "search"
    assert "results" in tool.content
    assert isinstance(user, ChatMessageUser)
    assert user.content == [
        ContentText(text="Here's the context before calling the tool."),
        ContentText(text="And here's my follow-up question."),
    ]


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

    assert [
        m.function if isinstance(m, ChatMessageTool) else m.role for m in result
    ] == [
        "tool1",
        "tool2",
        "user",
    ]
    assert result[-1].content == [
        ContentText(text="First query"),
        ContentText(text="Second query"),
    ]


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

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._google_parts"):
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

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._google_parts"):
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
    """Test inline_data of an unsupported type is skipped with a warning.

    Only images, wav/mp3 audio and PDFs have Inspect content, so inline data
    with any other MIME type must be dropped with a warning rather than
    mis-typed.
    """
    contents = [
        Content(
            role="model",
            parts=[
                Part(text="Here is the archive:"),
                Part(
                    inline_data=Blob(
                        mime_type="application/zip",
                        data=b"PK",
                    )
                ),
            ],
        ),
    ]

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._google_parts"):
        result = await messages_from_google(contents)

    message = result[0]
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    assert len(message.content) == 1
    assert isinstance(message.content[0], ContentText)
    assert message.content[0].text == "Here is the archive:"

    assert any("application/zip" in record.getMessage() for record in caplog.records)


_SIGNATURE = b"\xfb\xff\xfesignature"
_SIGNED = base64.b64encode(_SIGNATURE).decode()
_CALL = FunctionCall(id="call-1", name="bash", args={"cmd": "ls"})


def _reasoning(summary: str | None = None) -> ContentReasoning:
    return ContentReasoning(reasoning=_SIGNED, summary=summary, redacted=True)


# parts, the content every converter reads them as, and the functions called
_MODEL_TURNS: dict[str, tuple[list[Part], list[InspectContent], list[str]]] = {
    "signed thought": (
        [Part(text="hmm", thought=True, thought_signature=_SIGNATURE)],
        [_reasoning("hmm")],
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
    "text, bare signature": (
        [Part(text="hi"), Part(thought_signature=_SIGNATURE)],
        [ContentText(text="hi"), _reasoning()],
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
    "pdf": (
        [Part(inline_data=Blob(mime_type="application/pdf", data=b"%PDF"))],
        [ContentDocument(document="data:application/pdf;base64,JVBERg==")],
        [],
    ),
    "audio": (
        [Part(inline_data=Blob(mime_type="audio/wav", data=b"RIFF"))],
        [ContentAudio(audio="data:audio/wav;base64,UklGRg==", format="wav")],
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

    # replay sends a signature with the content after it, so not one after all of it
    if turn not in ("text, bare signature", "pdf", "audio"):
        replayed = (await google_content(MagicMock(), message)).parts or []
        signatures = [p.thought_signature for p in replayed if p.thought_signature]
        assert signatures == [_SIGNATURE]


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


async def test_messages_from_google_pairs_results_by_id() -> None:
    call, result = await messages_from_google(
        [
            Content(role="model", parts=[Part(function_call=_CALL)]),
            Content(
                role="user",
                parts=[
                    Part(
                        function_response=FunctionResponse(
                            id="call-1", name="bash", response={"output": "a.txt"}
                        )
                    )
                ],
            ),
        ]
    )

    assert isinstance(call, ChatMessageAssistant) and call.tool_calls
    assert isinstance(result, ChatMessageTool)
    assert result.tool_call_id == call.tool_calls[0].id == "call-1"


_CODE_TURN = [
    Part(
        executable_code=ExecutableCode(code="1+1", language=Language.PYTHON),
        thought_signature=_SIGNATURE,
    ),
    Part(
        code_execution_result=CodeExecutionResult(
            outcome=Outcome.OUTCOME_OK, output="2"
        ),
        thought_signature=b"result-signature",
    ),
    Part(text="It is 2."),
]
_SEARCH_TURN = [
    Part(
        tool_call=GoogleToolCall(
            id="s1", tool_type=ToolType.GOOGLE_SEARCH_WEB, args={"queries": ["x"]}
        ),
        thought_signature=_SIGNATURE,
    ),
    Part(function_call=_CALL),
    Part(
        tool_response=ToolResponse(
            id="s1", tool_type=ToolType.GOOGLE_SEARCH_WEB, response={"a": "b"}
        ),
        thought_signature=b"result-signature",
    ),
]


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("reader", ["messages_from_google", "bridge"])
@pytest.mark.parametrize("turn", [_CODE_TURN, _SEARCH_TURN], ids=["code", "search"])
async def test_a_result_in_a_later_chunk_stays_with_its_call(
    turn: list[Part], reader: str, split: bool
) -> None:
    """`Chat.send_message_stream()` records each chunk of a turn as its own `Content`."""
    history = [Content(role="user", parts=[Part(text="Go.")])]
    history += (
        [Content(role="model", parts=[part]) for part in turn]
        if split
        else [Content(role="model", parts=turn)]
    )
    if reader == "bridge":
        messages = messages_from_google_contents(
            [c.model_dump(mode="json", exclude_none=True) for c in history],
            None,
            handed=lambda _: frozenset({"bash"}),
        )
    else:
        messages = await messages_from_google(history)

    replies = [m for m in messages if isinstance(m, ChatMessageAssistant)]
    assert all(m.content or m.tool_calls for m in replies)
    [collapsed] = collapse_consecutive_assistant_messages(list(replies))
    assert isinstance(collapsed, ChatMessageAssistant)
    replayed = (await google_content(MagicMock(), collapsed)).parts
    assert replayed == turn


async def test_a_result_is_not_matched_across_a_user_turn() -> None:
    search, _, response = _SEARCH_TURN
    messages = await messages_from_google(
        [
            Content(role="model", parts=[search]),
            Content(role="user", parts=[Part(text="Wait.")]),
            Content(role="model", parts=[response]),
        ]
    )
    assert isinstance(messages[0].content, list)
    [tool_use] = messages[0].content
    assert isinstance(tool_use, ContentToolUse)
    assert tool_use.result == "{}"


async def test_a_model_turn_is_not_joined_to_a_user_turn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    search, _, response = _SEARCH_TURN
    messages = await messages_from_google(
        [
            Content(role="user", parts=[search]),
            Content(role="model", parts=[response, Part(text="Found it.")]),
        ]
    )
    assert [m.role for m in messages] == ["user", "assistant"]
    # the provider can't send a server tool call in a user message
    assert messages[0].content == ""
    assert "Skipping a ServerToolCallPart in a user turn." in caplog.text
    assert messages[1].text == "Found it."


@pytest.mark.parametrize("role", ["user", "model"])
async def test_ignoring_a_page_selection_warns(
    role: str, caplog: pytest.LogCaptureFixture
) -> None:
    part = Part(
        inline_data=Blob(mime_type="application/pdf", data=b"%PDF"),
        document_metadata=DocumentMetadata(start_page=2),
    )
    [message] = await messages_from_google([Content(role=role, parts=[part])])
    assert isinstance(message.content[0], ContentDocument)
    assert "Ignoring documentMetadata" in caplog.text


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("reader", ["messages_from_google", "bridge"])
async def test_a_code_result_answers_the_code_with_its_id(
    reader: str, split: bool
) -> None:
    parts = [
        *(
            Part(
                executable_code=ExecutableCode(id=id, code=id, language=Language.PYTHON)
            )
            for id in ("a", "b")
        ),
        *(
            Part(
                code_execution_result=CodeExecutionResult(
                    id=id, outcome=Outcome.OUTCOME_OK, output=f"{id} output"
                )
            )
            for id in ("a", "b")
        ),
    ]
    history = [
        Content(role="model", parts=chunk)
        for chunk in ([[p] for p in parts] if split else [parts])
    ]
    [message] = (
        await messages_from_google(history)
        if reader == "messages_from_google"
        else messages_from_google_contents(
            [c.model_dump(mode="json", exclude_none=True) for c in history], None
        )
    )
    assert [
        (c.arguments, c.result)
        for c in message.content
        if isinstance(c, ContentToolUse)
    ] == [("a", "a output"), ("b", "b output")]


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(("code_id", "result_id"), [("e1", None), (None, "e1")])
async def test_a_code_result_answers_the_code_before_it_unless_both_have_ids(
    code_id: str | None, result_id: str | None, split: bool
) -> None:
    code = Part(
        executable_code=ExecutableCode(id=code_id, code="1", language=Language.PYTHON)
    )
    result = Part(
        code_execution_result=CodeExecutionResult(
            id=result_id, outcome=Outcome.OUTCOME_OK, output="1"
        )
    )
    chunks = [[code], [result]] if split else [[code, result]]
    [message] = await messages_from_google(
        [Content(role="model", parts=chunk) for chunk in chunks]
    )
    [tool_use] = [c for c in message.content if isinstance(c, ContentToolUse)]
    assert tool_use.result == "1"


def _code(code: str, id: str | None = None) -> Part:
    return Part(
        executable_code=ExecutableCode(id=id, code=code, language=Language.PYTHON)
    )


def _code_output(output: str, id: str | None = None) -> Part:
    return Part(
        code_execution_result=CodeExecutionResult(
            id=id, outcome=Outcome.OUTCOME_OK, output=output
        )
    )


def _search(tool_type: ToolType | None, id: str | None = None) -> Part:
    return Part(
        tool_call=GoogleToolCall(
            id=id, tool_type=tool_type or ToolType.GOOGLE_SEARCH_WEB
        )
    )


def _found(result: str, tool_type: ToolType | None, id: str | None = None) -> Part:
    return Part(
        tool_response=ToolResponse(id=id, tool_type=tool_type, response={"r": result})
    )


_WEB, _IMAGE = ToolType.GOOGLE_SEARCH_WEB, ToolType.GOOGLE_SEARCH_IMAGE


async def _read_turn(reader: str, parts: list[Part], split: bool) -> list[ChatMessage]:
    """The messages a reader makes of a turn, whole or a part to a chunk."""
    history = [
        Content(role="model", parts=chunk)
        for chunk in ([[p] for p in parts] if split else [parts])
    ]
    if reader == "provider":
        choice = completion_choice_from_candidate(
            "gemini-3-pro-preview", Candidate(content=history[0])
        )
        return [choice.message]
    if reader == "messages_from_google":
        return await messages_from_google(history)
    return messages_from_google_contents(
        [c.model_dump(mode="json", exclude_none=True) for c in history], None
    )


async def _read_history(
    reader: str, parts: list[Part], split: bool
) -> list[ContentToolUse]:
    messages = await _read_turn(reader, parts, split)
    return [c for m in messages for c in m.content if isinstance(c, ContentToolUse)]


_READERS = [
    ("provider", False),
    *(
        (reader, split)
        for reader in ("messages_from_google", "bridge")
        for split in (False, True)
    ),
]


@pytest.mark.parametrize(("reader", "split"), _READERS)
@pytest.mark.parametrize(
    ("parts", "results"),
    [
        (
            [
                _search(_WEB),
                _search(_IMAGE),
                _found("web", _WEB),
                _found("image", _IMAGE),
            ],
            ['{"r": "web"}', '{"r": "image"}'],
        ),
        (
            [
                _search(_WEB, "s1"),
                _search(_WEB),
                _found("first", _WEB, "s1"),
                _found("second", _WEB),
            ],
            ['{"r": "first"}', '{"r": "second"}'],
        ),
        (
            [
                _search(_WEB),
                _found("first", _WEB),
                _search(_WEB),
                _found("second", _WEB),
            ],
            ['{"r": "first"}', '{"r": "second"}'],
        ),
        ([_search(_WEB), _found("web", None)], ['{"r": "web"}']),
        (
            [
                _code("print(0)", "A"),
                _code("print(1)"),
                _code_output("0", "A"),
                _code_output("1"),
            ],
            ["0", "1"],
        ),
        (
            [
                _code("print(0)"),
                _code("print(1)", "B"),
                _code_output("1", "B"),
                _code_output("0"),
            ],
            ["0", "1"],
        ),
        ([_code("print(0)"), _code("print(1)"), _code_output("1")], ["", "1"]),
        ([_code("print(0)", "A"), _code_output("9", "Z")], [""]),
        (
            [_code("print(0)"), Part(function_call=_CALL), _code_output("0")],
            ["0"],
        ),
        (
            # Inspect has no use for this search, which must not take the output
            [
                _code("print(0)"),
                _search(ToolType("code")),
                _code_output("0"),
                _found("s", ToolType("code")),
            ],
            ["0"],
        ),
        (
            [_code("print(0)"), _search(_WEB), _found("web", None), _code_output("0")],
            ["0", '{"r": "web"}'],
        ),
        (
            [
                _code("print(0)", "A"),
                _code("print(1)", "A"),
                _code_output("0", "A"),
                _code_output("1", "A"),
            ],
            ["0", "1"],
        ),
        (
            [
                _code("print(0)", "A"),
                _code("print(1)"),
                _code_output("1", "Z"),
                Part(text="Hm."),
                _code_output("0"),
            ],
            ["0", "1"],
        ),
    ],
    ids=[
        "searches of two types",
        "searches with and without an id",
        "searches in turn",
        "response without a type",
        "code with and without an id",
        "code without and with an id",
        "code without a result",
        "another code's result",
        "code beside a function",
        "a tool type named code",
        "code beside a response without a type",
        "a repeated id",
        "code that an earlier result can't answer",
    ],
)
async def test_each_server_tool_result_answers_one_call(
    reader: str, split: bool, parts: list[Part], results: list[str]
) -> None:
    assert [c.result for c in await _read_history(reader, parts, split)] == results


@pytest.mark.parametrize(("reader", "split"), _READERS)
@pytest.mark.parametrize(
    "parts",
    [
        [_search(_WEB), _search(_WEB), _found("a", _WEB), _found("b", _WEB)],
        [_search(_WEB), _search(_IMAGE), _found("a", None)],
        [_code("0"), _code("1"), _code_output("0"), _code_output("1")],
        [_code("0"), _code("1"), Part(function_call=_CALL), _code_output("0")],
        [
            _code("0"),
            _code("1"),
            _code("2", "B"),
            _code_output("2", "B"),
            _code_output("1"),
        ],
        [
            _code("print(0)"),
            _code("print(1)"),
            _code_output("1"),
            _code("print(2)"),
            Part(text="Hm."),
            _code_output("0"),
        ],
    ],
    ids=[
        "same type",
        "no type",
        "code",
        "code beside a function",
        "code after a pair",
        "code passed over",
    ],
)
async def test_a_server_tool_result_for_either_of_two_calls_is_rejected(
    reader: str, split: bool, parts: list[Part]
) -> None:
    error = BridgePolicyError if reader == "bridge" else ValueError
    with pytest.raises(error, match="more than one call"):
        await _read_history(reader, parts, split)


_URL_CONTEXT = ToolType.URL_CONTEXT


@pytest.mark.parametrize(("reader", "split"), _READERS)
@pytest.mark.parametrize(
    "parts",
    [
        [_code("0"), Part(function_call=_CALL), _code_output("0")],
        [_code("0", "A"), _code_output("0", "A"), Part(function_call=_CALL)],
        [
            _search(_WEB, "s1"),
            _found("web", _WEB, "s1"),
            Part(function_call=_CALL),
        ],
        [
            _code("0"),
            Part(function_call=_CALL),
            _code_output("0"),
            Part(function_call=_CALL.model_copy(update={"id": "c2"})),
        ],
        [
            _code("0", "A"),
            _code("1", "B"),
            _search(_WEB, "s1"),
            _code_output("0", "A"),
            _code_output("1", "B"),
            _found("web", _WEB, "s1"),
            Part(function_call=_CALL),
        ],
        [
            _code("0", "A"),
            _code("1", "B"),
            _code_output("1", "B"),
            _code_output("0", "A"),
        ],
        [
            _code("0", "A"),
            _search(_URL_CONTEXT, "u1"),
            Part(function_call=_CALL),
            _found("page", _URL_CONTEXT, "u1"),
            _code_output("0", "A"),
            _code("1"),
        ],
    ],
    ids=[
        "function before a result without an id",
        "function after code",
        "function after a search",
        "result between functions",
        "parallel tools",
        "results in reverse",
        "beside a tool Inspect leaves out",
    ],
)
async def test_server_tool_results_replay_where_they_were(
    reader: str, split: bool, parts: list[Part]
) -> None:
    # Gemini signs these calls, and one without a signature isn't replayed
    parts = [
        part.model_copy(update={"thought_signature": b"s"}) if part.tool_call else part
        for part in parts
    ]
    message = collapse_consecutive_assistant_messages(
        [m for m in await _read_turn(reader, parts, split) if m.role == "assistant"]
    )[0]
    assert isinstance(message, ChatMessageAssistant)
    message = ChatMessageAssistant.model_validate_json(message.model_dump_json())
    response = gemini_response_from_output(
        ModelOutput.from_message(message), "model", from_gemini=True
    )
    [*_, echoed] = messages_from_google_contents(
        [response["candidates"][0]["content"]], None
    )

    def order(parts: list[Part]) -> list[tuple[str, object]]:
        return [
            (field, getattr(value, "code", None) or getattr(value, "output", None))
            for part in parts
            for field in (
                "function_call",
                "tool_call",
                "tool_response",
                "executable_code",
                "code_execution_result",
            )
            if (value := getattr(part, field))
            and getattr(value, "tool_type", None) != _URL_CONTEXT
        ]

    bridged = Content.model_validate(response["candidates"][0]["content"])
    assert order(bridged.parts or []) == order(parts)
    assert isinstance(echoed, ChatMessageAssistant)
    for replay in (message, echoed):
        sent = await google_content(MagicMock(), replay)
        assert order(sent.parts or []) == order(parts)


def _search_turn(name: str) -> list[Part]:
    """A search whose response comes after a parallel call, then a signed call."""
    calls = [
        FunctionCall(id=f"{name}-{i}", name="read_file", args={}) for i in range(2)
    ]
    return [
        _search(_WEB, name).model_copy(update={"thought_signature": b"s"}),
        Part(function_call=calls[0]),
        _found(name, _WEB, name),
        Part(function_call=calls[1], thought_signature=b"f"),
    ]


async def _replayed_kinds(message: ChatMessageAssistant) -> list[list[str]]:
    """The calls and results that the provider and the bridge send for a message."""
    message = ChatMessageAssistant.model_validate_json(message.model_dump_json())
    response = gemini_response_from_output(
        ModelOutput.from_message(message), "model", from_gemini=True
    )
    return [
        [
            field
            for part in content.parts or []
            for field in ("tool_call", "tool_response", "function_call")
            if getattr(part, field)
        ]
        for content in (
            await google_content(MagicMock(), message),
            Content.model_validate(response["candidates"][0]["content"]),
        )
    ]


async def test_a_removed_call_does_not_move_a_result_past_the_next_one() -> None:
    [message] = await _read_turn("provider", _search_turn("a"), False)
    assert isinstance(message, ChatMessageAssistant)
    message.tool_calls = [c for c in message.tool_calls or [] if c.id == "a-1"]
    kinds = ["tool_call", "tool_response", "function_call"]
    assert await _replayed_kinds(message) == [kinds, kinds]


async def test_a_draft_images_signature_is_not_put_on_an_added_call() -> None:
    draft = Part(
        inline_data=Blob(mime_type="image/png", data=b"draft"),
        thought=True,
        thought_signature=b"draft",
    )
    [message] = await _read_turn("provider", [draft], False)
    assert isinstance(message, ChatMessageAssistant)
    message.tool_calls = [ToolCall(id="c", function="read_file", arguments={})]
    sent = (await google_content(MagicMock(), message)).parts or []
    assert [(bool(p.function_call), p.thought_signature) for p in sent] == [
        (False, b"draft"),
        (True, None),
    ]


async def test_joined_turns_keep_their_own_result_positions() -> None:
    turns = [
        (await _read_turn("provider", _search_turn(name), False))[0] for name in "ab"
    ]
    [message] = collapse_consecutive_assistant_messages(turns)
    assert isinstance(message, ChatMessageAssistant)
    kinds = ["tool_call", "function_call", "tool_response", "function_call"] * 2
    assert await _replayed_kinds(message) == [kinds, kinds]


async def test_a_result_after_a_removed_call_replays_before_later_text() -> None:
    parts = [
        _code("0", "A"),
        Part(function_call=_CALL),
        _code_output("0", "A"),
        Part(text="Done."),
    ]
    [message] = await _read_turn("provider", parts, False)
    assert isinstance(message, ChatMessageAssistant)
    message.tool_calls = None
    sent = (await google_content(MagicMock(), message)).parts or []
    assert [bool(p.executable_code) for p in sent] == [True, False, False]
    assert [p.text for p in sent] == [None, None, "Done."]


@pytest.mark.parametrize("media", ["application/pdf", "video/mp4"])
async def test_media_between_results_does_not_split_them(
    media: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.model._providers import google as provider

    monkeypatch.setattr(
        provider,
        "file_for_content",
        AsyncMock(return_value=File(uri="files/v", mime_type=media)),
    )

    def result(path: str) -> Part:
        return Part(
            function_response=FunctionResponse(
                id=path, name="read_file", response={"content": path}
            )
        )

    calls = [
        Part(function_call=FunctionCall(id=path, name="read_file", args={}))
        for path in ("a", "b")
    ]
    file = Part(inline_data=Blob(mime_type=media, data=b"file"))
    messages = await messages_from_google(
        [
            Content(role="model", parts=calls),
            Content(role="user", parts=[result("a"), file, result("b")]),
        ]
    )
    [_, results, user] = await provider.as_chat_messages(MagicMock(), messages)
    assert [
        part.function_response and part.function_response.id
        for part in results.parts or []
    ] == ["a", "b"]
    assert [bool(p.inline_data or p.file_data) for p in user.parts or []] == [True]


def test_reasoning_in_text_does_not_split_a_server_tool_turn() -> None:
    """The bridge reads its own `<think>` text as reasoning, wherever a client puts it."""
    parts = [
        _search(_WEB, "a"),
        Part(text='<think redacted="true">\nc2ln\n</think>'),
        _search(_WEB, "b"),
        _search(_WEB, "c"),
        _found("a", _WEB, "a"),
    ]
    wire = [part.model_dump(mode="json", exclude_none=True) for part in parts]
    [message] = messages_from_google_contents([{"role": "model", "parts": wire}], None)
    assert isinstance(message.content, list)
    assert [
        c.result if isinstance(c, ContentToolUse) else c.type for c in message.content
    ] == ['{"r": "a"}', "reasoning", "{}", "{}"]


async def test_a_server_tool_result_without_its_call_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert await _read_history("bridge", [_found("web", _WEB)], False) == []
    assert "without its call" in caplog.text


@pytest.mark.parametrize(
    ("contents", "joined"),
    [
        (
            [
                [_search(_WEB, "s1"), _search(_IMAGE)],
                [_found("image", _IMAGE)],
                [_found("web", _WEB, "s1")],
            ],
            [4],
        ),
        (
            [
                [_code("print(0)")],
                [Part(function_response=FunctionResponse(name="f", response={}))],
                [_code_output("0")],
            ],
            [1, 1, 1],
        ),
    ],
    ids=["to the last result", "not across a function's result"],
)
def test_join_split_server_tools(contents: list[list[Part]], joined: list[int]) -> None:
    result = join_split_server_tools([("model", parts) for parts in contents])
    assert [len(parts) for _, parts in result] == joined


def test_matching_server_tool_results_is_linear() -> None:
    """A client's history can hold any number of calls, each of its own type."""
    n = 20_000
    calls = [{"toolCall": {"toolType": f"t{i}"}} for i in range(n)]
    results = [{"toolResponse": {"toolType": f"t{i}"}} for i in range(n)]
    start = time.perf_counter()
    [(_, parts)] = join_split_server_tools([("model", calls), ("model", results)])
    assert len(parts) == 2 * n
    # about 0.2s; quadratic matching takes over a minute
    assert time.perf_counter() - start < 20
