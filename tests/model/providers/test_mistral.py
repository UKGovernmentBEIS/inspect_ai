import json
import logging
from typing import Any, Literal

import httpx2
import pytest
from test_helpers.utils import (
    no_network,
    skip_if_no_mistral,
    skip_if_no_mistral_package,
)

from inspect_ai._util.content import ContentImage, ContentText
from inspect_ai.model import (
    ChatMessage,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.tool import (
    ToolCallError,
    ToolInfo,
    ToolParam,
    ToolParams,
)


@pytest.fixture
def tiktok_tool_with_description_param():
    """Fixture that provides a tool with a parameter named 'description'.

    This tool is specifically designed to test handling of parameters named 'description',
    which previously caused issues with the Mistral API.
    """
    return ToolInfo(
        name="upload_tiktok_video",
        description="Upload a video to TikTok with description and tags.",
        parameters=ToolParams(
            type="object",
            properties={
                "video_path": ToolParam(
                    type="string",
                    description="The file path of the video to be uploaded",
                ),
                "description": ToolParam(
                    type="string",
                    description="The description for the TikTok video",
                ),
            },
            required=["video_path", "description"],
        ),
    )


@skip_if_no_mistral_package
def test_mistral_tool_schema_formatting(tiktok_tool_with_description_param):
    """Test that the tool schema is correctly formatted for the Mistral API.

    This test verifies that our tool schema conversion correctly includes the outer schema
    structure with type, properties, and required fields that Mistral expects.
    """
    from inspect_ai.model._providers.mistral import mistral_chat_tools

    # Convert the tool to Mistral format
    mistral_tools = mistral_chat_tools([tiktok_tool_with_description_param])

    # Verify the structure
    assert len(mistral_tools) == 1
    mistral_tool = mistral_tools[0]

    # Check that the tool has the correct type
    assert mistral_tool.type == "function"

    # Check that the function has the correct name and description
    assert mistral_tool.function.name == "upload_tiktok_video"
    assert (
        mistral_tool.function.description
        == "Upload a video to TikTok with description and tags."
    )

    # Check that the parameters have the correct structure
    params = mistral_tool.function.parameters
    assert params["type"] == "object"
    assert "properties" in params
    assert "required" in params
    assert params["required"] == ["video_path", "description"]

    # Check that the properties have the correct structure
    properties = params["properties"]
    assert "video_path" in properties
    assert "description" in properties
    assert properties["video_path"]["type"] == "string"
    assert properties["description"]["type"] == "string"


@pytest.mark.anyio
@skip_if_no_mistral
@skip_if_no_mistral_package
async def test_mistral_with_description_parameter(tiktok_tool_with_description_param):
    """Test that the Mistral API correctly accepts a tool with a parameter named 'description'.

    This test verifies that our fix for the tool schema formatting works correctly
    when calling the actual Mistral API.
    """
    model = get_model(
        "mistral/mistral-small-latest",
        config=GenerateConfig(
            temperature=0.0,
        ),
    )

    # Create a simple prompt
    messages = [
        ChatMessageUser(content="Hello, can you help me upload a video to TikTok?")
    ]

    # Use the tool with a parameter named 'description'
    tools = [tiktok_tool_with_description_param]

    try:
        # This should no longer raise an error with our fix
        result = await model.generate(messages, tools=tools)
        # If we get here, the test passed
        assert result is not None, "Expected a result from the model"
    except Exception as e:
        pytest.fail(f"Test failed with exception: {e}")


@skip_if_no_mistral_package
async def test_completion_content_chunks_image_url_string():
    """Test that ImageURLChunk with string URL converts to ContentImage."""
    from mistralai.client.models import ImageURLChunk

    from inspect_ai.model._providers.mistral import completion_content_chunks

    image = "data:image/png;base64,iVBORw0KGgo="
    chunk = ImageURLChunk(image_url=image)
    result = await completion_content_chunks(chunk)
    assert len(result) == 1
    assert isinstance(result[0], ContentImage)
    assert result[0].image == image


def _assert_image_url_placeholder(content: Any, url: str) -> None:
    assert isinstance(content, ContentText)
    assert content.text == f"[Image URL returned by the model, not downloaded: {url}]"


@skip_if_no_mistral_package
@pytest.mark.parametrize("detail", [None, "high"])
async def test_completion_content_chunks_image_url_is_not_downloaded(
    detail: Literal["low", "high"] | None,
) -> None:
    from mistralai.client.models import ImageURL, ImageURLChunk

    from inspect_ai.model._providers.mistral import completion_content_chunks

    url = "https://example.com/img.png"
    chunk = ImageURLChunk(
        image_url=url if detail is None else ImageURL(url=url, detail=detail)
    )
    with no_network() as (getaddrinfo, connect):
        result = await completion_content_chunks(chunk)

    getaddrinfo.assert_not_called()
    connect.assert_not_called()
    assert len(result) == 1
    _assert_image_url_placeholder(result[0], url)


@skip_if_no_mistral_package
async def test_completion_content_chunks_data_uri_object_keeps_detail() -> None:
    from mistralai.client.models import ImageURL, ImageURLChunk

    from inspect_ai.model._providers.mistral import completion_content_chunks

    image = "data:image/png;base64,iVBORw0KGgo="
    chunk = ImageURLChunk(image_url=ImageURL(url=image, detail="high"))
    with no_network():
        result = await completion_content_chunks(chunk)

    assert len(result) == 1
    assert isinstance(result[0], ContentImage)
    assert result[0].image == image
    assert result[0].detail == "high"


@skip_if_no_mistral_package
async def test_mistral_output_url_placeholder_replays_as_text() -> None:
    from mistralai.client.models import ImageURL, ImageURLChunk, TextChunk

    from inspect_ai.model._providers.mistral import (
        completion_content_chunks,
        mistral_content_chunk,
    )

    url = "https://example.com/img.png"
    chunk = ImageURLChunk(image_url=ImageURL(url=url, detail="high"))
    with no_network():
        content = (await completion_content_chunks(chunk))[0]
        replayed = await mistral_content_chunk(content)

    _assert_image_url_placeholder(content, url)
    assert isinstance(content, ContentText)
    assert isinstance(replayed, TextChunk)
    assert replayed.text == content.text


@skip_if_no_mistral_package
@pytest.mark.parametrize("detail", [None, "low"])
async def test_mistral_conversation_output_url_is_not_downloaded(
    detail: Literal["low", "high"] | None,
) -> None:
    from mistralai.client.models import ImageURL, ImageURLChunk

    from inspect_ai.model._providers.mistral_conversation import (
        content_from_mistral_content_chunk,
    )

    url = "https://example.com/img.png"
    chunk = ImageURLChunk(
        image_url=url if detail is None else ImageURL(url=url, detail=detail)
    )
    with no_network() as (getaddrinfo, connect):
        content = await content_from_mistral_content_chunk(chunk)

    getaddrinfo.assert_not_called()
    connect.assert_not_called()
    _assert_image_url_placeholder(content, url)


@skip_if_no_mistral_package
@pytest.mark.parametrize("detail", [None, "low"])
async def test_mistral_conversation_output_data_uri_unchanged(
    detail: Literal["low", "high"] | None,
) -> None:
    from mistralai.client.models import ImageURL, ImageURLChunk

    from inspect_ai.model._providers.mistral_conversation import (
        content_from_mistral_content_chunk,
    )

    image = "data:image/png;base64,iVBORw0KGgo="
    chunk = ImageURLChunk(
        image_url=image if detail is None else ImageURL(url=image, detail=detail)
    )
    with no_network():
        content = await content_from_mistral_content_chunk(chunk)

    assert isinstance(content, ContentImage)
    assert content.image == image
    assert content.detail == (detail or "auto")


@skip_if_no_mistral_package
async def test_mistral_output_image_url_warns_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai.client.models import ImageURLChunk

    from inspect_ai.model._providers.mistral import completion_content_chunks
    from inspect_ai.model._providers.mistral_conversation import (
        content_from_mistral_content_chunk,
    )

    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    with no_network(), caplog.at_level(logging.WARNING):
        await completion_content_chunks(
            ImageURLChunk(image_url="https://example.com/a.png")
        )
        await content_from_mistral_content_chunk(
            ImageURLChunk(image_url="https://example.org/b.png")
        )

    warnings = [
        r for r in caplog.records if "does not download image URLs" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "example" not in warnings[0].getMessage()


@skip_if_no_mistral_package
async def test_mistral_chat_forwards_config_extra_headers() -> None:
    """config.extra_headers must reach the chat completions request.

    The conversation-api path already merges them; this covers the chat path.
    """
    from unittest import mock
    from unittest.mock import AsyncMock, MagicMock

    import httpx2

    from inspect_ai.model._providers.mistral import MistralAPI
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    api = MistralAPI(
        model_name="mistral/mistral-small-latest",
        api_key="test-key",
        conversation_api=False,
    )

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> object:
        captured.update(kwargs)
        raise RuntimeError("stop after capture")

    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.sdk_configuration.async_client = httpx2.AsyncClient()
    client.chat.complete_async = AsyncMock(side_effect=_capture)

    with mock.patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        with pytest.raises(RuntimeError, match="stop after capture"):
            await api.generate(
                input=[ChatMessageUser(content="hi")],
                tools=[],
                tool_choice="none",
                config=GenerateConfig(
                    extra_headers={"x-custom-header": "custom-value"}
                ),
            )

    http_headers = captured["http_headers"]
    assert isinstance(http_headers, dict)
    assert http_headers["x-custom-header"] == "custom-value"
    assert HttpxHooks.REQUEST_ID_HEADER in http_headers


@skip_if_no_mistral_package
def test_mistral_reasoning_effort_mapping() -> None:
    """Mistral accepts only "high"/"none" — other Inspect values map to "high"."""
    from inspect_ai.model._providers.mistral_conversation import (
        mistral_reasoning_effort,
    )

    assert mistral_reasoning_effort("none") == "none"
    for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
        assert mistral_reasoning_effort(effort) == "high"


@skip_if_no_mistral_package
async def test_mistral_chat_forwards_reasoning_effort() -> None:
    """config.reasoning_effort must reach the chat completions request (mapped)."""
    from unittest import mock
    from unittest.mock import AsyncMock, MagicMock

    import httpx2

    from inspect_ai.model._providers.mistral import MistralAPI

    api = MistralAPI(
        model_name="mistral/mistral-medium-latest",
        api_key="test-key",
        conversation_api=False,
    )

    async def request_effort(config: GenerateConfig) -> object:
        captured: dict[str, object] = {}

        async def _capture(**kwargs: object) -> object:
            captured.update(kwargs)
            raise RuntimeError("stop after capture")

        client = MagicMock()
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        client.sdk_configuration.async_client = httpx2.AsyncClient()
        client.chat.complete_async = AsyncMock(side_effect=_capture)

        with mock.patch(
            "inspect_ai.model._providers.mistral.Mistral", return_value=client
        ):
            with pytest.raises(RuntimeError, match="stop after capture"):
                await api.generate(
                    input=[ChatMessageUser(content="hi")],
                    tools=[],
                    tool_choice="none",
                    config=config,
                )
        return captured.get("reasoning_effort", "OMITTED")

    assert await request_effort(GenerateConfig(reasoning_effort="low")) == "high"
    assert await request_effort(GenerateConfig(reasoning_effort="none")) == "none"
    assert await request_effort(GenerateConfig()) == "OMITTED"


@skip_if_no_mistral_package
@pytest.mark.parametrize("streaming", [False, True])
async def test_mistral_chat_forwards_sampling_config(streaming: bool) -> None:
    """Stop sequences, penalties and num_choices must reach the chat request."""
    from unittest import mock
    from unittest.mock import AsyncMock

    from inspect_ai.model._providers.mistral import MistralAPI

    api = MistralAPI(
        model_name="mistral/mistral-small-latest",
        api_key="test-key",
        conversation_api=False,
        streaming=streaming,
    )

    async def request_params(config: GenerateConfig) -> dict[str, object]:
        captured: dict[str, object] = {}

        async def _capture(**kwargs: object) -> object:
            captured.update(kwargs)
            raise RuntimeError("stop after capture")

        client = _mock_mistral_client()
        if streaming:
            client.chat.stream_async = AsyncMock(side_effect=_capture)
        else:
            client.chat.complete_async = AsyncMock(side_effect=_capture)

        with mock.patch(
            "inspect_ai.model._providers.mistral.Mistral", return_value=client
        ):
            with pytest.raises(RuntimeError, match="stop after capture"):
                await api.generate(
                    input=[ChatMessageUser(content="hi")],
                    tools=[],
                    tool_choice="none",
                    config=config,
                )
        return captured

    params = await request_params(
        GenerateConfig(
            stop_seqs=["END"],
            presence_penalty=0.5,
            frequency_penalty=0.25,
            num_choices=2,
        )
    )
    assert params["stop"] == ["END"]
    assert params["presence_penalty"] == 0.5
    assert params["frequency_penalty"] == 0.25
    assert params["n"] == 2

    params = await request_params(GenerateConfig())
    for key in ("stop", "presence_penalty", "frequency_penalty", "n"):
        assert key not in params


# -- Streaming (on_stream) ------------------------------------------------------


class _StreamCollector:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def __call__(self, event: Any) -> None:
        self.events.append(event)


@skip_if_no_mistral_package
def test_mistral_resolve_streaming_honors_on_stream() -> None:
    """Unset streaming is "auto": stream iff the caller passed on_stream."""
    from inspect_ai.model import ResponseSchema
    from inspect_ai.model._providers.mistral import MistralAPI
    from inspect_ai.model._stream import ModelStreamObserver, model_stream_observer
    from inspect_ai.util._json import JSONSchema

    def _api(**kwargs: Any) -> MistralAPI:
        return MistralAPI(model_name="mistral-large-latest", api_key="test", **kwargs)

    config = GenerateConfig()
    collector = _StreamCollector()

    api = _api()
    assert api.streaming is None
    assert api.resolve_streaming(config) is False
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert api.resolve_streaming(config) is True

        # auto mode declines requests carrying a response_schema
        schema_config = GenerateConfig(
            response_schema=ResponseSchema(
                name="schema", json_schema=JSONSchema(type="object")
            )
        )
        assert api.resolve_streaming(schema_config) is False
        assert _api(streaming=True).resolve_streaming(schema_config) is True

        # explicit opt-out wins over an on_stream callback
        assert _api(streaming=False).resolve_streaming(config) is False

    # explicit opt-in streams without a callback
    assert _api(streaming=True).resolve_streaming(config) is True

    # -M args are YAML-parsed so "auto" arrives as a string; a typo'd value
    # raises rather than silently forcing streaming on or off
    assert _api(streaming="auto").streaming is None
    with pytest.raises(ValueError, match="streaming"):
        _api(streaming="always")


@skip_if_no_mistral_package
async def test_mistral_completion_from_stream() -> None:
    """The stream accumulator reconstructs the completion and reports deltas."""
    from mistralai.client.models import (
        CompletionChunk,
        CompletionEvent,
        CompletionResponseStreamChoice,
        DeltaMessage,
        FunctionCall,
        TextChunk,
        ThinkChunk,
        ToolCall,
        UsageInfo,
    )

    from inspect_ai.model._providers.mistral import mistral_completion_from_stream
    from inspect_ai.model._stream import (
        ModelStreamObserver,
        StreamReasoningEvent,
        StreamTextEvent,
        StreamToolCallEvent,
        model_stream_observer,
    )

    def _chunk(
        choices: list[CompletionResponseStreamChoice],
        usage: UsageInfo | None = None,
    ) -> CompletionEvent:
        return CompletionEvent(
            data=CompletionChunk(
                id="cmpl-1",
                model="mistral-large-latest",
                created=123,
                choices=choices,
                usage=usage,
            )
        )

    events = [
        # reasoning arrives as ThinkChunk content pieces
        _chunk(
            [
                CompletionResponseStreamChoice(
                    index=0,
                    delta=DeltaMessage(
                        role="assistant",
                        content=[ThinkChunk(thinking=[TextChunk(text="hmm")])],
                    ),
                    finish_reason=None,
                )
            ]
        ),
        _chunk(
            [
                CompletionResponseStreamChoice(
                    index=0, delta=DeltaMessage(content="hel"), finish_reason=None
                )
            ]
        ),
        _chunk(
            [
                CompletionResponseStreamChoice(
                    index=0,
                    delta=DeltaMessage(
                        tool_calls=[
                            ToolCall(
                                id="call_1",
                                index=0,
                                function=FunctionCall(name="bash", arguments="{"),
                            )
                        ]
                    ),
                    finish_reason=None,
                )
            ]
        ),
        # continuation fragment for the same tool call index
        _chunk(
            [
                CompletionResponseStreamChoice(
                    index=0,
                    delta=DeltaMessage(
                        tool_calls=[
                            ToolCall(
                                index=0,
                                function=FunctionCall(
                                    name="", arguments='"cmd": "ls"}'
                                ),
                            )
                        ]
                    ),
                    finish_reason="tool_calls",
                )
            ]
        ),
        # final chunk carries usage
        _chunk(
            [], usage=UsageInfo(prompt_tokens=3, completion_tokens=7, total_tokens=10)
        ),
    ]

    async def _events() -> Any:
        for event in events:
            yield event

    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        completion = await mistral_completion_from_stream(_events())

    # final completion accumulated from the chunks
    choice = completion.choices[0]
    assert choice.finish_reason == "tool_calls"
    message = choice.message
    assert message is not None
    content = message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ThinkChunk)
    think_text = content[0].thinking[0]
    assert isinstance(think_text, TextChunk) and think_text.text == "hmm"
    assert isinstance(content[1], TextChunk)
    assert content[1].text == "hel"
    tool_calls = message.tool_calls
    assert isinstance(tool_calls, list) and tool_calls[0].id == "call_1"
    assert tool_calls[0].function.name == "bash"
    assert tool_calls[0].function.arguments == '{"cmd": "ls"}'
    assert completion.usage.total_tokens == 10

    # deltas were reported to on_stream (with tool fragments attributed)
    assert [type(e) for e in collector.events] == [
        StreamReasoningEvent,
        StreamTextEvent,
        StreamToolCallEvent,
        StreamToolCallEvent,
    ]
    assert collector.events[0].reasoning == "hmm"
    assert collector.events[1].text == "hel"
    assert collector.events[3].id == "call_1"
    assert collector.events[3].function == "bash"
    assert collector.events[3].arguments == '"cmd": "ls"}'


@skip_if_no_mistral_package
async def test_mistral_stream_gated_without_on_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an on_stream consumer only usage/heartbeat progress runs.

    Explicit streaming=true callers stream without asking for stream events,
    so delta construction (on_stream support code) must not run for them.
    """
    from mistralai.client.models import (
        CompletionChunk,
        CompletionEvent,
        CompletionResponseStreamChoice,
        DeltaMessage,
        UsageInfo,
    )

    import inspect_ai.model._providers.mistral as mistral_module
    from inspect_ai.model._providers.mistral import mistral_completion_from_stream
    from inspect_ai.model._stream import ModelStreamObserver, model_stream_observer

    async def fail(delta: Any) -> None:
        raise AssertionError("delta reported without an on_stream consumer")

    monkeypatch.setattr(mistral_module, "report_model_stream_delta", fail)

    def _chunk(
        choices: list[CompletionResponseStreamChoice],
        usage: UsageInfo | None = None,
    ) -> CompletionEvent:
        return CompletionEvent(
            data=CompletionChunk(
                id="cmpl-1",
                model="mistral-large-latest",
                created=123,
                choices=choices,
                usage=usage,
            )
        )

    events = [
        _chunk(
            [
                CompletionResponseStreamChoice(
                    index=0,
                    delta=DeltaMessage(role="assistant", content="hel"),
                    finish_reason=None,
                )
            ]
        ),
        _chunk(
            [
                CompletionResponseStreamChoice(
                    index=0, delta=DeltaMessage(content="lo"), finish_reason="stop"
                )
            ]
        ),
        _chunk(
            [], usage=UsageInfo(prompt_tokens=3, completion_tokens=7, total_tokens=10)
        ),
    ]

    async def _events() -> Any:
        for event in events:
            yield event

    observer = ModelStreamObserver("test", None)
    with model_stream_observer(observer):
        completion = await mistral_completion_from_stream(_events())

    # response assembly and the usage progress channel are unaffected
    message = completion.choices[0].message
    assert message is not None and message.content == "hello"
    assert observer._tokens_current == 7


@skip_if_no_mistral_package
async def test_mistral_stream_parallel_tool_calls_without_index() -> None:
    """Parallel calls with no server index don't collapse into one slot.

    The SDK defaults an absent index to 0, so slotting must not trust the
    default: each id-bearing fragment starts a new call.
    """
    from mistralai.client.models import (
        CompletionChunk,
        CompletionEvent,
        CompletionResponseStreamChoice,
        DeltaMessage,
        FunctionCall,
        ToolCall,
    )

    from inspect_ai.model._providers.mistral import mistral_completion_from_stream

    async def _events() -> Any:
        yield CompletionEvent(
            data=CompletionChunk(
                id="cmpl-1",
                model="mistral-large-latest",
                choices=[
                    CompletionResponseStreamChoice(
                        index=0,
                        delta=DeltaMessage(
                            tool_calls=[
                                ToolCall(
                                    id="call_a",
                                    function=FunctionCall(
                                        name="bash", arguments='{"a": 1}'
                                    ),
                                ),
                                ToolCall(
                                    id="call_b",
                                    function=FunctionCall(
                                        name="python", arguments='{"b": 2}'
                                    ),
                                ),
                            ]
                        ),
                        finish_reason="tool_calls",
                    )
                ],
            )
        )

    completion = await mistral_completion_from_stream(_events())
    message = completion.choices[0].message
    assert message is not None
    tool_calls = message.tool_calls
    assert isinstance(tool_calls, list) and len(tool_calls) == 2
    assert tool_calls[0].id == "call_a"
    assert tool_calls[0].function.arguments == '{"a": 1}'
    assert tool_calls[1].id == "call_b"
    assert tool_calls[1].function.arguments == '{"b": 2}'


@skip_if_no_mistral_package
async def test_mistral_completion_from_stream_text_only() -> None:
    """All-string fragments join into plain string content."""
    from mistralai.client.models import (
        CompletionChunk,
        CompletionEvent,
        CompletionResponseStreamChoice,
        DeltaMessage,
    )

    from inspect_ai.model._providers.mistral import mistral_completion_from_stream

    async def _events() -> Any:
        fragments: list[tuple[str, Any]] = [("hel", None), ("lo", "stop")]
        for text, finish in fragments:
            yield CompletionEvent(
                data=CompletionChunk(
                    id="cmpl-1",
                    model="mistral-large-latest",
                    choices=[
                        CompletionResponseStreamChoice(
                            index=0,
                            delta=DeltaMessage(content=text),
                            finish_reason=finish,
                        )
                    ],
                )
            )

    completion = await mistral_completion_from_stream(_events())
    message = completion.choices[0].message
    assert message is not None and message.content == "hello"
    assert completion.choices[0].finish_reason == "stop"


@skip_if_no_mistral_package
async def test_mistral_completion_from_stream_missing_usage_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stream ending without usage warns rather than under-counting silently."""
    from mistralai.client.models import (
        CompletionChunk,
        CompletionEvent,
        CompletionResponseStreamChoice,
        DeltaMessage,
    )

    from inspect_ai.model._providers.mistral import mistral_completion_from_stream

    async def _events() -> Any:
        yield CompletionEvent(
            data=CompletionChunk(
                # unique model name: warn_once dedupes on message text
                # process-wide, and other stream tests also omit usage
                id="cmpl-1",
                model="mistral-missing-usage-test",
                choices=[
                    CompletionResponseStreamChoice(
                        index=0,
                        delta=DeltaMessage(content="hi"),
                        finish_reason="stop",
                    )
                ],
            )
        )

    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._providers.mistral"):
        completion = await mistral_completion_from_stream(_events())
    assert completion.usage.total_tokens == 0
    assert any(
        "reported no token usage for a streamed response" in record.message
        for record in caplog.records
    )


@skip_if_no_mistral_package
async def test_mistral_streaming_true_warns_on_conversation_api(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An explicit streaming=true is ignored by the Conversation API — warn."""
    from inspect_ai.model import ModelOutput
    from inspect_ai.model._providers import mistral as mistral_provider

    async def _conversation_generate(**kwargs: Any) -> ModelOutput:
        return ModelOutput.from_content(
            model="mistral-conversation-warn-test", content="hi"
        )

    monkeypatch.setattr(
        mistral_provider, "mistral_conversation_generate", _conversation_generate
    )
    api = mistral_provider.MistralAPI(
        # unique model name: warn_once dedupes on message text process-wide
        model_name="mistral-conversation-warn-test",
        api_key="test",
        conversation_api=True,
        streaming=True,
    )
    with caplog.at_level(logging.WARNING, logger="inspect_ai.model._providers.mistral"):
        await api.generate(
            [ChatMessageUser(content="hi")], [], "auto", GenerateConfig()
        )
    assert any(
        "no effect on the Conversation API" in record.message
        for record in caplog.records
    )


def _mistral_sdk_stream(body: bytes) -> Any:
    """A real SDK event stream over a canned SSE body (HTTP 200)."""
    from mistralai.client.models import CompletionEvent
    from mistralai.client.utils import unmarshal_json
    from mistralai.client.utils.eventstreaming import EventStreamAsync

    response = httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body,
        request=httpx2.Request("POST", "https://api.mistral.ai/v1/chat/completions"),
    )
    return EventStreamAsync(
        response, lambda raw: unmarshal_json(raw, CompletionEvent), sentinel="[DONE]"
    )


def _sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


_MISTRAL_CHUNK = dict(
    id="cmpl-1",
    model="mistral-large-latest",
    created=123,
    choices=[dict(index=0, delta=dict(content="hel"), finish_reason=None)],
)


@skip_if_no_mistral_package
@pytest.mark.parametrize(
    ("error_frame", "kind"),
    [
        # the error object Mistral documents for its API: `code` is a 4-digit
        # internal id and `type` uses Mistral's own vocabulary. Its 429 body:
        (
            dict(
                object="error",
                message="Service tier capacity exceeded for this model.",
                type="service_tier_capacity_exceeded",
                param=None,
                code="3505",
            ),
            "rate_limit",
        ),
        # any other Mistral-vocabulary error after HTTP 200 is server-side
        (
            dict(
                object="error",
                message="Internal error",
                type="unexpected_error",
                param=None,
                code="9999",
            ),
            "transient",
        ),
        # the OpenAI-compatible envelope, classified by status-like code or
        # by type
        (dict(error=dict(message="Unavailable", code=503)), "transient"),
        (dict(error=dict(message="Slow down", type="rate_limit_error")), "rate_limit"),
        (
            dict(error=dict(message="Unavailable", type="service_unavailable")),
            "transient",
        ),
        # no code/type at all: an error frame is assumed to be a server-side
        # failure
        (dict(error=dict(message="Unavailable")), "transient"),
        # only a code that positively identifies a client error stays unretried
        (
            dict(error=dict(message="Bad request", type="invalid_request", code=400)),
            None,
        ),
    ],
)
async def test_mistral_stream_error_frame_classified(
    error_frame: dict[str, Any], kind: str | None
) -> None:
    """A server error frame mid-stream is classified like a status would be.

    The mistralai SDK decodes every frame as a `CompletionEvent` and has no
    error-event handling, so an error frame surfaces as a raw pydantic
    `ValidationError` from the stream iterator.
    """
    from pydantic import ValidationError

    from inspect_ai.model import RetryDecision
    from inspect_ai.model._providers.mistral import (
        MistralAPI,
        MistralStreamError,
        mistral_completion_from_stream,
    )

    stream = _mistral_sdk_stream(_sse(_MISTRAL_CHUNK) + _sse(error_frame))
    with pytest.raises(MistralStreamError, match="delivered an error") as ex:
        await mistral_completion_from_stream(stream)
    assert isinstance(ex.value.__cause__, ValidationError)

    api = MistralAPI(model_name="mistral-large-latest", api_key="test")
    decision = api.should_retry(ex.value)
    assert isinstance(decision, RetryDecision)
    if kind is None:
        assert decision.retry is False
    else:
        assert decision.retry is True and decision.kind == kind


@skip_if_no_mistral_package
async def test_mistral_stream_schema_mismatch_not_retried() -> None:
    """A frame that fails validation without an error payload propagates as-is."""
    from pydantic import ValidationError

    from inspect_ai.model._providers.mistral import (
        MistralAPI,
        mistral_completion_from_stream,
    )

    stream = _mistral_sdk_stream(_sse(dict(unexpected=True)))
    with pytest.raises(ValidationError) as ex:
        await mistral_completion_from_stream(stream)

    api = MistralAPI(model_name="mistral-large-latest", api_key="test")
    assert bool(api.should_retry(ex.value)) is False


@skip_if_no_mistral_package
async def test_mistral_completion_from_stream_empty() -> None:
    from inspect_ai.model._providers.mistral import mistral_completion_from_stream

    async def _events() -> Any:
        return
        yield

    with pytest.raises(RuntimeError, match="without delivering any chunks"):
        await mistral_completion_from_stream(_events())


@skip_if_no_mistral
async def test_mistral_stream_end_to_end() -> None:
    """Passing on_stream alone enables streaming on the chat-completions path."""
    from inspect_ai.model._stream import StreamTextEvent

    events: list[Any] = []

    async def collect(event: Any) -> None:
        events.append(event)

    model = get_model(
        "mistral/mistral-small-latest",
        conversation_api=False,
        config=GenerateConfig(max_tokens=256, temperature=0.0),
    )
    response = await model.generate(
        input=[ChatMessageUser(content="This is a test string. What are you?")],
        on_stream=collect,
    )
    assert len(response.completion) >= 1
    streamed = "".join(e.text for e in events if isinstance(e, StreamTextEvent))
    assert streamed == response.completion


def _mock_mistral_client() -> Any:
    from unittest.mock import MagicMock

    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.sdk_configuration.async_client = httpx2.AsyncClient()
    return client


@skip_if_no_mistral_package
async def test_mistral_chat_output_records_response_id() -> None:
    from unittest import mock
    from unittest.mock import AsyncMock

    from mistralai.client.models import (
        AssistantMessage,
        ChatCompletionChoice,
        ChatCompletionResponse,
        UsageInfo,
    )

    from inspect_ai.model._providers.mistral import MistralAPI

    api = MistralAPI(
        model_name="mistral/mistral-small-latest",
        api_key="test-key",
        conversation_api=False,
    )
    client = _mock_mistral_client()
    client.chat.complete_async = AsyncMock(
        return_value=ChatCompletionResponse(
            id="mistral-response",
            object="chat.completion",
            model="mistral-small-latest",
            created=0,
            usage=UsageInfo(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=AssistantMessage(content="hi"),
                    finish_reason="stop",
                )
            ],
        )
    )

    with mock.patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert output.response_id == "mistral-response"


@skip_if_no_mistral_package
@pytest.mark.parametrize("cached_tokens", [None, 0, 900])
async def test_mistral_chat_usage_reports_cached_tokens(
    cached_tokens: int | None,
) -> None:
    """Cached prompt tokens move out of the full-rate input count.

    `prompt_tokens` includes them, so a cache hit reports the remainder
    as `input_tokens` and the cached share as `input_tokens_cache_read`;
    without cache details the usage is unchanged. The usage payload is
    built with `model_validate` so the test does not depend on the SDK
    declaring the details type: newer SDKs coerce it to a typed object,
    older ones leave a plain dict, and both shapes are read.
    """
    from unittest import mock
    from unittest.mock import AsyncMock

    from mistralai.client.models import (
        AssistantMessage,
        ChatCompletionChoice,
        ChatCompletionResponse,
        UsageInfo,
    )

    from inspect_ai.model._providers.mistral import MistralAPI

    api = MistralAPI(
        model_name="mistral/mistral-small-latest",
        api_key="test-key",
        conversation_api=False,
    )
    client = _mock_mistral_client()
    client.chat.complete_async = AsyncMock(
        return_value=ChatCompletionResponse(
            id="mistral-response",
            object="chat.completion",
            model="mistral-small-latest",
            created=0,
            usage=UsageInfo.model_validate(
                {
                    "prompt_tokens": 1000,
                    "completion_tokens": 10,
                    "total_tokens": 1010,
                    "prompt_tokens_details": (
                        {"cached_tokens": cached_tokens}
                        if cached_tokens is not None
                        else None
                    ),
                }
            ),
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=AssistantMessage(content="hi"),
                    finish_reason="stop",
                )
            ],
        )
    )

    with mock.patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert output.usage is not None
    assert output.usage.input_tokens == 1000 - (cached_tokens or 0)
    assert output.usage.input_tokens_cache_read == cached_tokens
    assert output.usage.output_tokens == 10
    assert output.usage.total_tokens == 1010


@skip_if_no_mistral_package
async def test_mistral_conversation_output_records_conversation_id() -> None:
    from unittest import mock
    from unittest.mock import AsyncMock

    from mistralai.client.models import (
        ConversationResponse,
        ConversationUsageInfo,
        MessageOutputEntry,
    )

    from inspect_ai.model._providers.mistral import MistralAPI

    api = MistralAPI(model_name="mistral/mistral-small-latest", api_key="test-key")
    client = _mock_mistral_client()
    client.beta.conversations.start_async = AsyncMock(
        return_value=ConversationResponse(
            conversation_id="conv_response",
            outputs=[MessageOutputEntry(content="hi")],
            usage=ConversationUsageInfo(
                prompt_tokens=1, completion_tokens=1, total_tokens=2
            ),
        )
    )

    with mock.patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert output.response_id == "conv_response"


@skip_if_no_mistral_package
@pytest.mark.parametrize(
    ("config_system", "input", "expected"),
    [
        pytest.param(
            "From config.",
            [ChatMessageUser(content="hello")],
            "From config.",
            id="config",
        ),
        pytest.param(
            None,
            [
                ChatMessageSystem(content="From input."),
                ChatMessageUser(content="hello"),
            ],
            "From input.",
            id="input",
        ),
        pytest.param(
            "From config.",
            [
                ChatMessageSystem(content="From input."),
                ChatMessageSystem(content="Also from input."),
                ChatMessageUser(content="hello"),
            ],
            "From config.\n\nFrom input.\n\nAlso from input.",
            id="config-and-input",
        ),
        pytest.param(
            "",
            [
                ChatMessageSystem(content="From input."),
                ChatMessageUser(content="hello"),
            ],
            "From input.",
            id="empty-config-and-input",
        ),
        pytest.param(
            "Same text.",
            [ChatMessageSystem(content="Same text."), ChatMessageUser(content="hello")],
            "Same text.\n\nSame text.",
            id="config-and-equal-input",
        ),
        pytest.param(
            "\n  From config. \n",
            [
                ChatMessageSystem(content="  From input.\n"),
                ChatMessageUser(content="hello"),
            ],
            "\n  From config. \n\n\n  From input.\n",
            id="surrounding-whitespace",
        ),
        pytest.param(
            "From config.",
            [
                ChatMessageUser(content="hello"),
                ChatMessageSystem(content="After the user message."),
            ],
            "From config.\n\nAfter the user message.",
            id="config-and-later-input",
        ),
        pytest.param(None, [ChatMessageUser(content="hello")], None, id="none"),
    ],
)
async def test_mistral_conversation_sends_each_system_message_once(
    config_system: str | None, input: list[ChatMessage], expected: str | None
) -> None:
    """`instructions` has each system message once, and is unset without one."""
    from unittest import mock
    from unittest.mock import AsyncMock

    from mistralai.client.models import (
        ConversationResponse,
        ConversationUsageInfo,
        MessageOutputEntry,
    )
    from mistralai.client.types import UNSET

    client = _mock_mistral_client()
    client.beta.conversations.start_async = AsyncMock(
        return_value=ConversationResponse(
            conversation_id="conv_response",
            outputs=[MessageOutputEntry(content="hi")],
            usage=ConversationUsageInfo(
                prompt_tokens=1, completion_tokens=1, total_tokens=2
            ),
        )
    )

    # Model.generate() turns config.system_message into a message, so call it
    # rather than MistralAPI.generate()
    model = get_model("mistral/mistral-small-latest", api_key="test-key", memoize=False)
    with mock.patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        await model.generate(input, config=GenerateConfig(system_message=config_system))

    client.beta.conversations.start_async.assert_awaited_once()
    request = client.beta.conversations.start_async.await_args.kwargs
    assert request["instructions"] == (UNSET if expected is None else expected)
    assert len(request["inputs"]) == 1


@skip_if_no_mistral_package
@pytest.mark.parametrize(
    "outputs,stop_reason",
    [
        pytest.param(["call"], "tool_calls", id="function call"),
        pytest.param(
            ["call_object_arguments"],
            "tool_calls",
            id="function call with object arguments",
        ),
        pytest.param(["call", "call"], "tool_calls", id="several function calls"),
        pytest.param(["text", "call"], "tool_calls", id="text then function call"),
        pytest.param(["call", "text"], "tool_calls", id="function call then text"),
        pytest.param(
            ["web_search", "call"], "tool_calls", id="web search then function call"
        ),
        pytest.param(
            ["call", "code_interpreter"],
            "tool_calls",
            id="function call then code execution",
        ),
        pytest.param(["text"], "stop", id="text"),
        pytest.param(["web_search"], "stop", id="web search"),
        pytest.param(["code_interpreter"], "stop", id="code execution"),
        pytest.param(["web_search", "text"], "stop", id="web search then text"),
        pytest.param([], "stop", id="no outputs"),
    ],
)
async def test_mistral_conversation_stop_reason(
    outputs: list[str], stop_reason: str
) -> None:
    """The turn stops for tool calls exactly when the caller has a function to run.

    Tools that Mistral runs itself (web search, code execution) and any text in
    the same reply make no difference.
    """
    from unittest.mock import AsyncMock, patch

    from mistralai.client.models import (
        ConversationResponse,
        ConversationUsageInfo,
        FunctionCallEntry,
        MessageOutputEntry,
        ToolExecutionEntry,
    )

    from inspect_ai.model._providers.mistral import MistralAPI

    def _entry(
        kind: str, index: int
    ) -> FunctionCallEntry | MessageOutputEntry | ToolExecutionEntry:
        if kind in ("call", "call_object_arguments"):
            return FunctionCallEntry(
                tool_call_id=f"call_{index}",
                name="get_time",
                arguments="{}" if kind == "call" else {},
            )
        elif kind == "text":
            return MessageOutputEntry(content="It is noon.")
        else:
            return ToolExecutionEntry(name=kind, arguments="{}")

    api = MistralAPI(model_name="mistral-small-latest", api_key="test-key")
    client = _mock_mistral_client()
    client.beta.conversations.start_async = AsyncMock(
        return_value=ConversationResponse(
            conversation_id="conv_time",
            outputs=[_entry(kind, index) for index, kind in enumerate(outputs)],
            usage=ConversationUsageInfo(
                prompt_tokens=1, completion_tokens=1, total_tokens=2
            ),
        )
    )

    with patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="What time is it?")],
            tools=[ToolInfo(name="get_time", description="Get the current time")],
            tool_choice="auto",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert len(output.message.tool_calls or []) == sum(
        kind.startswith("call") for kind in outputs
    )
    assert output.stop_reason == stop_reason


@skip_if_no_mistral_package
@pytest.mark.parametrize("conversation_api", [False, True])
async def test_mistral_converted_status_error_is_a_rejection(
    conversation_api: bool,
) -> None:
    """A 400 converted to output arrives before any output or usage."""
    from unittest import mock
    from unittest.mock import AsyncMock

    from mistralai.client.errors import SDKError

    from inspect_ai.model._providers.mistral import MistralAPI

    body = '{"message": "Prompt contains 40000 tokens, too large for model with maximum context length 32000"}'
    error = SDKError(
        "API error occurred",
        httpx2.Response(
            400, request=httpx2.Request("POST", "https://api.mistral.ai"), text=body
        ),
        body,
    )
    api = MistralAPI(
        model_name="mistral/mistral-small-latest",
        api_key="test-key",
        conversation_api=conversation_api,
        streaming=False,
    )
    client = _mock_mistral_client()
    client.chat.complete_async = AsyncMock(side_effect=error)
    client.beta.conversations.start_async = AsyncMock(side_effect=error)

    with mock.patch("inspect_ai.model._providers.mistral.Mistral", return_value=client):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"
    assert output._rejection is True


@skip_if_no_mistral_package
@pytest.mark.parametrize(
    "error,expected",
    [
        (None, "result text"),
        (ToolCallError("unknown", "boom"), "Error: boom"),
    ],
)
async def test_mistral_tool_message_error(
    error: ToolCallError | None, expected: str
) -> None:
    from mistralai.client.models import FunctionResultEntry

    from inspect_ai.model._providers.mistral import mistral_chat_message
    from inspect_ai.model._providers.mistral_conversation import (
        mistral_conversation_inputs,
    )

    message = ChatMessageTool(
        content="result text", tool_call_id="call_1", function="f", error=error
    )

    chat = await mistral_chat_message(message)
    assert chat.content == expected

    _, inputs = await mistral_conversation_inputs([message])
    assert len(inputs) == 1
    assert isinstance(inputs[0], FunctionResultEntry)
    assert inputs[0].result == expected
