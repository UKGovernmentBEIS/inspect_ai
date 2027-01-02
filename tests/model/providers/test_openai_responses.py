import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Literal, cast

import anyio
import pytest
from test_helpers.utils import skip_if_no_openai, skip_if_trio, with_timeout

from inspect_ai import Task, eval, eval_async
from inspect_ai._util.constants import NO_CONTENT
from inspect_ai._util.content import ContentData, ContentReasoning, ContentText
from inspect_ai.dataset import Sample
from inspect_ai.model import GenerateConfig, ModelOutput, get_model
from inspect_ai.model._chat_message import ChatMessageAssistant, ChatMessageTool
from inspect_ai.model._openai_responses import (
    MESSAGE_ID,
    MESSAGE_PHASE,
    _openai_input_items_from_chat_message_assistant,
)
from inspect_ai.model._providers.openai_compatible import ModelInfo
from inspect_ai.model._stream import (
    ModelStreamObserver,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_observer,
)
from inspect_ai.solver import generate, use_tools, user_message
from inspect_ai.tool._tool_info import ToolInfo


def get_responses_model(config: GenerateConfig = GenerateConfig()):
    return get_model(
        "openai/gpt-4o-mini",
        config=config,
        responses_api=True,
    )


@skip_if_no_openai
def test_openai_responses_api():
    log = eval(
        Task(dataset=[Sample(input="This is a test string. What are you?")]),
        model=get_responses_model(
            config=GenerateConfig(
                max_tokens=50,
                temperature=0.5,
                top_p=1.0,
            )
        ),
    )[0]
    assert log.status == "success"


@skip_if_no_openai
def test_openai_responses_assistant_messages():
    log = eval(
        Task(dataset=[Sample(input="Please tell me your favorite color")]),
        solver=[
            generate(),
            user_message("Terrific! Now share your favorite shape."),
            generate(),
            user_message("Delightful! Now share your favorite texture."),
        ],
        model=get_responses_model(),
    )[0]
    assert log.status == "success"


@skip_if_no_openai
@skip_if_trio
@with_timeout(390)
async def test_openai_responses_pro_mode():
    # Pro mode polls a background response until OpenAI finishes it. The eval's
    # attempt ends before the test's own timeout, so a response that never
    # finishes fails the attempt by name and is cancelled. The flaky retry
    # cancels any attempt still running at 800 s, leaving the eval's shielded
    # cleanup time to finish before the 900 s pytest timeout.
    logs = await eval_async(
        Task(dataset=[Sample(input="Please tell me your favorite color")]),
        model="openai/gpt-6.1-sol",
        reasoning_mode="pro",
        attempt_timeout=360,
        max_retries=0,
    )
    # eval_async absorbs cancellation; re-raise it so the test timeout or the
    # retry deadline reports itself
    await anyio.lowlevel.checkpoint_if_cancelled()
    assert logs and logs[0].status != "cancelled", "eval_async was cancelled"
    # the traceback names the attempt timeout, which the message does not
    assert logs[0].status == "success", (
        logs[0].error.traceback if logs[0].error else None
    )


@skip_if_no_openai
def test_openai_responses_no_store():
    log = eval(
        Task(), model="openai/gpt-6-luna", model_args=dict(responses_store=False)
    )[0]
    assert log.status == "success"


@skip_if_no_openai
async def test_openai_responses_metadata_round_trip():
    """Request metadata sent via extra_body is echoed back as ModelOutput.metadata."""
    model = get_responses_model(
        config=GenerateConfig(
            max_tokens=50,
            extra_body={"metadata": {"foo": "bar"}},
        )
    )
    output = await model.generate("This is a test string. What are you?")
    assert output.metadata == {"foo": "bar"}


def test_image_generation_call_output():
    """Test that ImageGenerationCall produces ContentImage."""
    from openai.types.responses.response_output_item import ImageGenerationCall

    from inspect_ai._util.content import ContentImage
    from inspect_ai.model._openai_responses import _process_response_output_items

    outputs = [
        ImageGenerationCall(
            id="img_123",
            result="base64encodeddata",
            status="completed",
            type="image_generation_call",
        )
    ]
    content, tool_calls, logprobs, has_tool_calls = _process_response_output_items(
        outputs, []
    )
    assert len(content) == 1
    assert isinstance(content[0], ContentImage)
    assert "base64,base64encodeddata" in content[0].image


def test_image_generation_call_incomplete():
    """Test that incomplete ImageGenerationCall produces no content."""
    from openai.types.responses.response_output_item import ImageGenerationCall

    from inspect_ai.model._openai_responses import _process_response_output_items

    outputs = [
        ImageGenerationCall(
            id="img_456",
            result=None,
            status="in_progress",
            type="image_generation_call",
        )
    ]
    content, tool_calls, logprobs, has_tool_calls = _process_response_output_items(
        outputs, []
    )
    assert len(content) == 0


def test_oversized_tool_call_arguments_truncated_for_replay():
    """Oversized arguments are truncated in the verbatim replay cache.

    OpenAI rejects input `arguments` strings longer than 1,048,576 chars
    (it imposes no such limit on output), so caching an oversized string
    verbatim would 400 every subsequent request.
    """
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._openai_responses import (
        _MAX_FUNCTION_CALL_ARGUMENTS,
        _process_response_output_items,
        _tool_call_items_from_assistant_message,
        assistant_internal,
    )

    init_sample_assistant_internal()

    raw_arguments = '{"command":"' + ("x" * 2_000_000) + '","}malformed'
    outputs = [
        ResponseFunctionToolCall(
            type="function_call",
            id="fc_1",
            call_id="call_1",
            name="bash",
            arguments=raw_arguments,
        )
    ]
    _content, tool_calls, _logprobs, has_tool_calls = _process_response_output_items(
        outputs, []
    )

    assert has_tool_calls
    assert tool_calls[0].parse_error is not None
    assert tool_calls[0].arguments == {}
    cached = assistant_internal().tool_calls["call_1"]
    assert len(cached["arguments"]) <= _MAX_FUNCTION_CALL_ARGUMENTS

    items = _tool_call_items_from_assistant_message(
        ChatMessageAssistant(content="", tool_calls=tool_calls)
    )
    assert len(items[0]["arguments"]) <= _MAX_FUNCTION_CALL_ARGUMENTS


def test_tool_call_arguments_within_limit_cached_verbatim():
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._openai_responses import (
        _process_response_output_items,
        assistant_internal,
    )

    init_sample_assistant_internal()

    raw_arguments = '{"command": "ls"}'
    outputs = [
        ResponseFunctionToolCall(
            type="function_call",
            id="fc_1",
            call_id="call_1",
            name="bash",
            arguments=raw_arguments,
        )
    ]
    _process_response_output_items(outputs, [])

    assert assistant_internal().tool_calls["call_1"]["arguments"] == raw_arguments


def test_each_message_replays_a_call_id_with_its_own_arguments():
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._openai_responses import (
        _process_response_output_items,
        _tool_call_items_from_assistant_message,
    )

    init_sample_assistant_internal()
    _, [generated], _, _ = _process_response_output_items(
        [
            ResponseFunctionToolCall(
                type="function_call",
                id="fc_1",
                call_id="call_1",
                name="bash",
                arguments='{"command": "ls old"}',
            )
        ],
        [],
    )
    # an earlier message's call under the id, which approval changed
    changed = replace(generated, arguments={"command": "ls safe"})

    replayed = [
        _tool_call_items_from_assistant_message(
            ChatMessageAssistant(content="", tool_calls=[call])
        )[0]
        for call in (changed, generated)
    ]

    assert replayed == [
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "bash",
            "arguments": '{"command": "ls safe"}',
        },
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "bash",
            "arguments": '{"command": "ls old"}',
        },
    ]


def test_oversized_tool_call_arguments_truncated_on_cache_miss():
    """Valid-but-oversized arguments are truncated in the cache-miss fallback.

    When a tool call isn't in the assistant_internal replay cache (e.g. a
    message history constructed outside this sample), its arguments are
    re-serialized from the parsed dict — which for valid oversized JSON
    regenerates the oversized string.
    """
    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._openai_responses import (
        _MAX_FUNCTION_CALL_ARGUMENTS,
        _tool_call_items_from_assistant_message,
    )
    from inspect_ai.tool._tool_call import ToolCall

    init_sample_assistant_internal()

    message = ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(
                id="call_1",
                function="bash",
                arguments={"command": "x" * 2_000_000},
            )
        ],
    )
    items = _tool_call_items_from_assistant_message(message)

    assert len(items[0]["arguments"]) <= _MAX_FUNCTION_CALL_ARGUMENTS


def test_non_consecutive_reasoning_blocks_filtering():
    """Test that non-consecutive ContentReasoning blocks are both kept."""
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="First reasoning", signature="r1"),
            ContentText(text="Middle text"),
            ContentReasoning(reasoning="Second reasoning", signature="r2"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)
    reasoning_items = [item for item in items if item.get("type") == "reasoning"]

    assert len(reasoning_items) == 2
    ids = {item["id"] for item in reasoning_items}
    assert ids == {"r1", "r2"}


def test_mixed_reasoning_blocks_filtering():
    """Test that all ContentReasoning blocks are preserved regardless of position."""
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="First reasoning", signature="r1"),
            ContentText(text="Text 1"),
            ContentReasoning(reasoning="Second reasoning", signature="r2"),
            ContentReasoning(reasoning="Third reasoning", signature="r3"),
            ContentReasoning(reasoning="Fourth reasoning", signature="r4"),
            ContentText(text="Text 2"),
            ContentReasoning(reasoning="Fifth reasoning", signature="r5"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)
    reasoning_items = [item for item in items if item.get("type") == "reasoning"]

    assert len(reasoning_items) == 5
    ids = {item["id"] for item in reasoning_items}
    assert ids == {"r1", "r2", "r3", "r4", "r5"}


def test_items_without_real_ids_omit_id_key():
    """Test that synthesized items omit 'id' rather than sending an explicit null."""
    # No MESSAGE_ID internal and no reasoning signature -> no real ids available
    message = ChatMessageAssistant(
        content=[
            ContentText(text="Synthesized text"),
            ContentReasoning(reasoning="Some reasoning"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)

    message_items = [item for item in items if item.get("type") == "message"]
    reasoning_items = [item for item in items if item.get("type") == "reasoning"]
    assert len(message_items) == 1
    assert len(reasoning_items) == 1
    assert "id" not in message_items[0]
    assert "id" not in reasoning_items[0]

    # replayed items with real ids keep them
    message = ChatMessageAssistant(
        content=[
            ContentText(text="Replayed text", internal={MESSAGE_ID: "msg_1"}),
            ContentReasoning(reasoning="Some reasoning", signature="rs_1"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)

    message_items = [item for item in items if item.get("type") == "message"]
    reasoning_items = [item for item in items if item.get("type") == "reasoning"]
    assert message_items[0]["id"] == "msg_1"
    assert reasoning_items[0]["id"] == "rs_1"


async def test_responses_api_invalid_prompt_content_filter():
    """Test that invalid_prompt error in responses API returns content_filter."""
    from openai.types.responses import Response, ResponseError

    mock_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        error=ResponseError(
            code="invalid_prompt",
            message="Prompt was blocked by content filter",
        ),
        status="failed",
    )

    output, _ = await _generate_responses_with_mock(mock_response)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert "blocked by content filter" in output.completion
    # invalid_prompt converts via the same handler as the other block codes,
    # so it carries the refusal StopDetails like they do
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.type == "refusal"


async def test_responses_api_null_model_falls_back_to_requested_model():
    """A response that omits `model` must not fail ModelOutput validation.

    Meta's Model API streams a refusal-only response whose `model` is null;
    the SDK types it as required, so we fall back to the requested name.
    """
    from openai.types.responses import Response

    mock_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model=None,
        object="response",
        output=[],
        tools=[],
        status="completed",
    )

    output, _ = await _generate_responses_with_mock(mock_response)
    assert isinstance(output, ModelOutput)
    assert output.model == "gpt-4o"


async def test_responses_api_incomplete_content_filter_with_tool_calls():
    """An incomplete response with content_filter preserves stop_reason and stop_details with tool calls."""
    from openai.types.responses import Response, ResponseFunctionToolCall
    from openai.types.responses.response import IncompleteDetails

    tool_call = ResponseFunctionToolCall(
        id="call_1",
        call_id="call_1",
        type="function_call",
        name="test_tool",
        arguments='{"arg": "value"}',
    )
    mock_response = Response.model_construct(
        id="resp_content_filter_tool_calls",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[tool_call],
        tools=[],
        status="incomplete",
        incomplete_details=IncompleteDetails(reason="content_filter"),
    )

    output, _ = await _generate_responses_with_mock(mock_response)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output.choices[0].stop_reason == "content_filter"
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.type == "content_filter"
    assert (
        output.choices[0].stop_details.explanation
        == "Response incomplete: content_filter"
    )
    assert output.message.tool_calls is not None
    assert len(output.message.tool_calls) == 1


async def test_responses_api_incomplete_max_output_tokens_with_tool_calls():
    """An incomplete response with max_output_tokens preserves stop_reason with tool calls."""
    from openai.types.responses import Response, ResponseFunctionToolCall
    from openai.types.responses.response import IncompleteDetails

    tool_call = ResponseFunctionToolCall(
        id="call_1",
        call_id="call_1",
        type="function_call",
        name="test_tool",
        arguments='{"arg": "value"}',
    )
    mock_response = Response.model_construct(
        id="resp_max_tokens_tool_calls",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[tool_call],
        tools=[],
        status="incomplete",
        incomplete_details=IncompleteDetails(reason="max_output_tokens"),
    )

    output, _ = await _generate_responses_with_mock(mock_response)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "max_tokens"
    assert output.choices[0].stop_reason == "max_tokens"
    assert output.message.tool_calls is not None
    assert len(output.message.tool_calls) == 1


async def _generate_responses_with_mock(
    mock_response,
    config: GenerateConfig = GenerateConfig(),
    background: bool | None = None,
    capture_request: dict | None = None,
    create_error: Exception | None = None,
):
    """Run generate_responses() against a mocked client returning mock_response (or raising create_error)."""
    from unittest.mock import AsyncMock, MagicMock

    from openai._types import NOT_GIVEN

    from inspect_ai.model._providers.openai_responses import generate_responses
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    client = MagicMock()
    client.responses = MagicMock()
    client.responses.create = AsyncMock(
        return_value=mock_response, side_effect=create_error
    )

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    model_info = MagicMock()
    model_info.is_o_series.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = False

    result = await generate_responses(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-4o",
        input=[],
        tools=[],
        tool_choice="auto",
        config=config,
        background=background,
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        synthesize_phase=False,
        model_info=model_info,
        batcher=None,
    )
    if capture_request is not None:
        capture_request.update(client.responses.create.call_args.kwargs)
    return result


async def test_responses_api_terminal_error_block_code_converts() -> None:
    """A terminal `model_response.error` with a recognized block code converts.

    The raise for terminal response errors is caught by the same handler as
    mid-stream errors, so recognized block codes convert to `content_filter`
    on every responses path (non-streaming included), while unrecognized
    codes still raise `OpenAIResponseError` with their retry classification.
    """
    from openai.types.responses import Response, ResponseError

    from inspect_ai.model._openai import OpenAIResponseError

    blocked_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        error=ResponseError.model_construct(
            code="content_policy_violation",
            message="Your prompt was blocked by our content policy.",
        ),
        status="failed",
    )
    output, model_call = await _generate_responses_with_mock(blocked_response)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert "blocked" in output.completion
    assert model_call.error is True

    server_error_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        error=ResponseError.model_construct(
            code="server_error",
            message="The model had an error while generating a response.",
        ),
        status="failed",
    )
    with pytest.raises(OpenAIResponseError) as excinfo:
        await _generate_responses_with_mock(server_error_response)
    assert excinfo.value.code == "server_error"


async def test_responses_api_terminal_bio_policy_converts() -> None:
    """A terminal biological-risk policy error becomes a content filter stop."""
    from openai.types.responses import Response, ResponseError

    blocked_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        error=ResponseError.model_construct(
            code="bio_policy",
            message="This content was flagged for possible biological risk.",
        ),
        status="failed",
    )
    output, model_call = await _generate_responses_with_mock(blocked_response)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert "biological risk" in output.completion
    assert output.response_id == "resp_test"
    assert model_call.error is True


@pytest.mark.parametrize(
    "has_output,has_usage,background",
    [
        pytest.param(False, False, False, id="nothing"),
        pytest.param(False, False, True, id="nothing-background"),
        pytest.param(True, False, False, id="output"),
        pytest.param(False, True, False, id="usage"),
        pytest.param(True, True, True, id="output-and-usage-background"),
    ],
)
async def test_responses_api_terminal_error_rejection_and_usage(
    has_output: bool, has_usage: bool, background: bool
) -> None:
    """A terminal response error carries the response's usage, and is a rejection only without output or usage."""
    from openai.types.responses import (
        Response,
        ResponseError,
        ResponseOutputMessage,
        ResponseOutputText,
        ResponseUsage,
    )

    blocked_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        # the served model differs from the requested one
        model="gpt-4o-2024-08-06",
        object="response",
        output=[
            ResponseOutputMessage(
                id="msg_1",
                content=[
                    ResponseOutputText(annotations=[], text="par", type="output_text")
                ],
                role="assistant",
                status="incomplete",
                type="message",
            )
        ]
        if has_output
        else [],
        tools=[],
        usage=ResponseUsage.model_validate(
            dict(
                input_tokens=10,
                input_tokens_details=dict(cache_write_tokens=0, cached_tokens=0),
                output_tokens=3,
                output_tokens_details=dict(reasoning_tokens=0),
                total_tokens=13,
            )
        )
        if has_usage
        else None,
        error=ResponseError.model_construct(
            code="content_policy_violation",
            message="Your prompt was blocked by our content policy.",
        ),
        status="failed",
    )
    output, _ = await _generate_responses_with_mock(
        blocked_response, background=background
    )
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output._rejection is (not has_output and not has_usage)
    if has_usage:
        assert output.usage is not None
        assert output.usage.output_tokens == 3
        # recovered usage names the model that served it
        assert output.model == "gpt-4o-2024-08-06"
    else:
        assert output.usage is None
        assert output.model == "gpt-4o"


async def test_responses_api_bad_request_is_rejection() -> None:
    """A converted status error is a rejection."""
    import httpx2
    from openai import BadRequestError

    error = BadRequestError(
        message="blocked",
        response=httpx2.Response(
            status_code=400, request=httpx2.Request("POST", "https://example.com")
        ),
        body=dict(
            message="Your prompt was blocked by our content policy.",
            code="content_policy_violation",
        ),
    )
    output, _ = await _generate_responses_with_mock(None, create_error=error)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output._rejection is True


async def test_responses_api_metadata_surfaced():
    """Response-level metadata is surfaced as ModelOutput.metadata."""
    from openai.types.responses import Response

    mock_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        metadata={"safeguards": "flagged"},
        status="completed",
    )
    output, _ = await _generate_responses_with_mock(mock_response)
    assert isinstance(output, ModelOutput)
    assert output.metadata == {"safeguards": "flagged"}


async def test_responses_api_no_metadata():
    """ModelOutput.metadata is None when the response carries no metadata."""
    from openai.types.responses import Response

    mock_response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        status="completed",
    )
    output, _ = await _generate_responses_with_mock(mock_response)
    assert isinstance(output, ModelOutput)
    assert output.metadata is None


def _response_with_input_transformations(reasons: list[str]) -> Any:
    from openai.types.responses import Response
    from openai.types.responses.response import InputTransformation

    return Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-6.2-sol",
        object="response",
        output=[],
        tools=[],
        status="completed",
        input_transformations=[
            InputTransformation.model_validate(
                {"id": f"rs_{i}", "action": "removed", "reason": r, "type": "reasoning"}
            )
            for i, r in enumerate(reasons)
        ],
    )


async def test_responses_api_warns_when_reasoning_removed() -> None:
    """Reasoning the API removed from the input warns once per reason."""
    from unittest.mock import patch

    response = _response_with_input_transformations(
        ["prefix_mismatch", "prefix_mismatch", "end_user_mismatch"]
    )
    with patch("inspect_ai.model._providers.openai_responses.warn_once") as mock_warn:
        await _generate_responses_with_mock(response)
    messages = [call.args[1] for call in mock_warn.call_args_list]
    removed = [m for m in messages if "removed replayed reasoning" in m]
    assert len(removed) == 2
    assert all("gpt-6.2-sol" in m for m in removed)
    assert any("(reason: prefix_mismatch)" in m for m in removed)
    assert any("(reason: end_user_mismatch)" in m for m in removed)


async def test_responses_api_no_warning_for_turn_boundary() -> None:
    """turn_boundary removal is the model's normal behavior, so it doesn't warn."""
    from unittest.mock import patch

    response = _response_with_input_transformations(["turn_boundary"])
    with patch("inspect_ai.model._providers.openai_responses.warn_once") as mock_warn:
        await _generate_responses_with_mock(response)
    messages = [call.args[1] for call in mock_warn.call_args_list]
    assert not any("removed replayed reasoning" in m for m in messages)


def _completed_mock_response():
    from openai.types.responses import Response

    return Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-5.6-sol",
        object="response",
        output=[],
        tools=[],
        status="completed",
    )


def test_model_usage_from_response_preserves_cache_write_tokens() -> None:
    from openai.types.responses import Response
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai.model._providers.openai_responses import model_usage_from_response

    response = Response.model_construct(
        id="resp_test",
        created_at=0.0,
        model="gpt-4o",
        object="response",
        output=[],
        tools=[],
        usage=ResponseUsage(
            input_tokens=150,
            output_tokens=20,
            total_tokens=170,
            input_tokens_details=InputTokensDetails(
                cached_tokens=40,
                cache_write_tokens=30,
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=5),
        ),
        status="completed",
    )

    usage = model_usage_from_response(response)

    assert usage is not None
    assert usage.input_tokens == 80
    assert usage.input_tokens_cache_read == 40
    assert usage.input_tokens_cache_write == 30
    assert usage.output_tokens == 20
    assert usage.reasoning_tokens == 5
    assert usage.total_tokens == 170


async def test_responses_api_pro_mode_defaults_to_background() -> None:
    request: dict = {}
    await _generate_responses_with_mock(
        _completed_mock_response(),
        config=GenerateConfig(reasoning_mode="pro"),
        capture_request=request,
    )
    assert request["background"] is True


async def test_responses_api_pro_mode_respects_explicit_background() -> None:
    request: dict = {}
    await _generate_responses_with_mock(
        _completed_mock_response(),
        config=GenerateConfig(reasoning_mode="pro"),
        background=False,
        capture_request=request,
    )
    assert request["background"] is False


async def test_responses_api_no_background_by_default() -> None:
    request: dict = {}
    await _generate_responses_with_mock(
        _completed_mock_response(), capture_request=request
    )
    assert "background" not in request


async def test_background_response_retries_openai_connection_error() -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    import httpx2
    from openai import APIConnectionError

    from inspect_ai.model._providers.openai_responses import (
        wait_for_background_response,
    )

    completed_response = _completed_mock_response()
    pending_response = completed_response.model_copy(update={"status": "in_progress"})

    client = MagicMock()
    client.responses.retrieve = AsyncMock(
        side_effect=[
            APIConnectionError(request=httpx2.Request("GET", "https://example.com")),
            completed_response,
        ]
    )

    with patch(
        "inspect_ai.model._providers.openai_responses.anyio.sleep",
        new=AsyncMock(),
    ):
        response = await wait_for_background_response(client, pending_response)

    assert response is completed_response
    assert client.responses.retrieve.await_count == 2


async def test_background_response_reraises_connection_error_on_exhaustion() -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    import httpx2
    import pytest
    from openai import APIConnectionError

    from inspect_ai.model._providers.openai_responses import (
        wait_for_background_response,
    )

    pending_response = _completed_mock_response().model_copy(
        update={"status": "in_progress"}
    )
    connection_error = APIConnectionError(
        request=httpx2.Request("GET", "https://example.com")
    )
    client = MagicMock()
    client.responses.retrieve = AsyncMock(side_effect=connection_error)

    with (
        patch(
            "inspect_ai.model._providers.openai_responses.anyio.sleep",
            new=AsyncMock(),
        ),
        pytest.raises(APIConnectionError) as exc_info,
    ):
        await wait_for_background_response(client, pending_response)

    assert exc_info.value is connection_error
    assert client.responses.retrieve.await_count == 5


async def test_background_response_attempt_timeout_cancels_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """attempt_timeout ends a background response that never finishes.

    It also cancels the job with OpenAI. `test_openai_responses_pro_mode`
    relies on this to fail an attempt before its test timeout.
    """
    from unittest.mock import AsyncMock

    import anyio
    import tenacity

    from inspect_ai.model._model import AttemptTimeoutError
    from inspect_ai.model._providers.openai import OpenAIAPI

    queued = _completed_mock_response().model_copy(update={"status": "queued"})
    in_progress = queued.model_copy(update={"status": "in_progress"})
    polled: list[str] = []
    cancelled: list[str] = []

    # the attempt's timeout scope, found by its distinct duration, so the test
    # can expire it at a set point rather than race the wall clock
    attempt_timeout = 3600
    attempt_scopes: list[anyio.CancelScope] = []
    real_move_on_after = anyio.move_on_after

    def move_on_after(delay: float | None, shield: bool = False) -> anyio.CancelScope:
        scope = real_move_on_after(delay, shield=shield)
        if delay == attempt_timeout:
            attempt_scopes.append(scope)
        return scope

    async def retrieve(response_id: str) -> Any:
        polled.append(response_id)
        if len(polled) > 1:
            # still pending when the attempt times out
            (scope,) = attempt_scopes
            scope.deadline = anyio.current_time()
            await anyio.Event().wait()
        return in_progress

    async def cancel(response_id: str) -> None:
        # completes only if the cancel request is shielded from the timeout
        await anyio.lowlevel.checkpoint()
        cancelled.append(response_id)

    real_sleep = anyio.sleep

    async def short_sleep(delay: float) -> None:
        await real_sleep(min(delay, 0.01))

    model = get_model(
        "openai/gpt-6.1-sol", api_key="test", memoize=False, responses_api=True
    )
    assert isinstance(model.api, OpenAIAPI)
    responses = model.api.client.responses
    create = AsyncMock(return_value=queued)
    monkeypatch.setattr(responses, "create", create)
    monkeypatch.setattr(responses, "retrieve", retrieve)
    monkeypatch.setattr(responses, "cancel", cancel)
    monkeypatch.setattr("inspect_ai.model._model.anyio.move_on_after", move_on_after)
    monkeypatch.setattr(
        "inspect_ai.model._providers.openai_responses.anyio.sleep", short_sleep
    )
    try:
        # backstop in case the attempt timeout stops interrupting the poll
        with anyio.fail_after(10), pytest.raises(tenacity.RetryError) as exc_info:
            await model.generate(
                "Please tell me your favorite color",
                config=GenerateConfig(
                    reasoning_mode="pro",
                    attempt_timeout=attempt_timeout,
                    max_retries=0,
                ),
            )
    finally:
        await model.api.aclose()

    assert isinstance(exc_info.value.last_attempt.exception(), AttemptTimeoutError)
    assert create.call_args.kwargs["background"] is True
    assert polled == [queued.id, queued.id]
    assert cancelled == [queued.id]


def test_fix_function_tool_parameters_string_to_dict():
    """Test that string parameters in FunctionTool are parsed to dicts."""
    from openai.types.responses import FunctionTool, Response

    from inspect_ai.model._providers.openai_responses import (
        _fix_function_tool_parameters,
    )

    tool = FunctionTool.model_construct(
        name="test_tool",
        type="function",
        parameters='{"type":"object","properties":{}}',
        strict=False,
    )
    response = Response.model_construct(
        id="test",
        created_at=0.0,
        model="test",
        object="response",
        output=[],
        parallel_tool_calls=False,
        tool_choice="auto",
        tools=[tool],
    )

    _fix_function_tool_parameters(response)

    dumped = response.model_dump()
    assert dumped["tools"][0]["parameters"] == {"type": "object", "properties": {}}


def test_chat_messages_from_compact_response():
    """Test that chat_messages_from_compact_response correctly converts compaction response."""
    from openai.types.responses import CompactedResponse, ResponseCompactionItem
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai._util.content import ContentData
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # Create a mock CompactedResponse with a ResponseCompactionItem
    compaction_item = ResponseCompactionItem(
        id="comp_123",
        encrypted_content="encrypted_data_here",
        type="compaction",
    )

    response = CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[compaction_item],
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    result = chat_messages_from_compact_response(response)

    # Verify the result is a list with a single ChatMessageUser
    assert len(result) == 1
    assert isinstance(result[0], ChatMessageUser)

    # Verify the content has the compaction metadata
    content = result[0].content
    assert isinstance(content, list)
    assert len(content) == 1
    assert isinstance(content[0], ContentData)

    metadata = content[0].data
    assert metadata["compaction_metadata"]["type"] == "openai_compact"
    assert metadata["compaction_metadata"]["id"] == "comp_123"
    assert metadata["compaction_metadata"]["encrypted_content"] == "encrypted_data_here"


_COMPACTION_ITEMS = [
    pytest.param(
        {"type": "compaction", "id": "cmp_123", "encrypted_content": "encrypted"},
        id="with an id",
    ),
    pytest.param(
        {"type": "compaction", "id": None, "encrypted_content": "encrypted"},
        id="with a null id",
    ),
    pytest.param(
        {"type": "compaction", "encrypted_content": "encrypted"}, id="without an id"
    ),
]


@pytest.mark.parametrize("compaction", _COMPACTION_ITEMS)
async def test_a_compaction_item_in_input_is_read_as_the_provider_reads_one(
    compaction: dict[str, Any],
) -> None:
    from openai.types.responses import CompactedResponse, ResponseCompactionItem

    from inspect_ai.model import (
        messages_from_openai_responses,
        messages_to_openai_responses,
    )
    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # assistant items as clients write them, which wait to be grouped
    items: list[Any] = [
        {"role": "user", "content": "Earlier"},
        {"role": "assistant", "content": "Before."},
        compaction,
        {"role": "assistant", "content": "After."},
        {"role": "user", "content": "Go on"},
    ]

    messages = await messages_from_openai_responses(items, "gpt-5.4-mini")

    assert [m.role for m in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    # held as the provider holds the compaction endpoint's item, which always
    # has an id
    given = {"id": None, **compaction}
    [held] = chat_messages_from_compact_response(
        CompactedResponse.model_construct(
            output=[ResponseCompactionItem.model_construct(**given)]
        )
    )
    if "id" in compaction:
        assert messages[2].content == held.content
    else:
        assert messages[2].content == [
            ContentData(
                data={
                    "compaction_metadata": {
                        "type": "openai_compact",
                        "encrypted_content": "encrypted",
                    }
                }
            )
        ]
    # written back as the item it was read from, in its place
    written = await messages_to_openai_responses(messages)
    assert [(item.get("type"), item.get("role")) for item in written] == [
        ("message", "user"),
        ("message", "assistant"),
        ("compaction", None),
        ("message", "assistant"),
        ("message", "user"),
    ]
    assert dict(written[2]) == compaction


@pytest.mark.parametrize(
    ("compaction", "says"),
    [
        ({"type": "compaction", "id": "cmp_123"}, "encrypted_content must be a string"),
        (
            {"type": "compaction", "id": 7, "encrypted_content": "encrypted"},
            "id must be a non-empty string or null",
        ),
        (
            {"type": "compaction", "id": "", "encrypted_content": "encrypted"},
            "id must be a non-empty string or null",
        ),
    ],
    ids=["no encrypted_content", "an id that isn't a string", "an empty id"],
)
async def test_a_compaction_item_that_cannot_be_read_is_refused(
    compaction: dict[str, Any], says: str
) -> None:
    from inspect_ai.model import messages_from_openai_responses

    with pytest.raises(ValueError, match=says):
        await messages_from_openai_responses([cast(Any, compaction)], "gpt-5.4-mini")


def test_the_agent_bridge_still_refuses_a_compaction_item() -> None:
    # A bridged agent's compaction item could reach a provider that can't
    # take it, and would bypass the bridge's own compaction.
    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input

    compaction: Any = {"type": "compaction", "encrypted_content": "encrypted"}

    with pytest.raises(RuntimeError, match="not supported by the agent bridge"):
        messages_from_responses_input([compaction], tools=[])


def test_chat_messages_from_compact_response_no_compaction_item():
    """Test that chat_messages_from_compact_response raises on missing compaction item."""
    import pytest
    from openai.types.responses import CompactedResponse
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # Create a CompactedResponse without a ResponseCompactionItem
    response = CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[],  # No compaction item
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    with pytest.raises(ValueError, match="No ResponseCompactionItem found"):
        chat_messages_from_compact_response(response)


def test_model_usage_from_compact_response():
    """Test that model_usage_from_compact_response correctly extracts usage."""
    from openai.types.responses import CompactedResponse, ResponseCompactionItem
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai.model._openai_responses import model_usage_from_compact_response

    compaction_item = ResponseCompactionItem(
        id="comp_123",
        encrypted_content="encrypted_data_here",
        type="compaction",
    )

    response = CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[compaction_item],
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    usage = model_usage_from_compact_response(response)

    assert usage is not None
    assert usage.input_tokens == 100
    assert usage.output_tokens == 50
    assert usage.total_tokens == 150


def test_model_usage_from_compact_response_preserves_cache_write_tokens() -> None:
    from openai.types.responses import CompactedResponse, ResponseCompactionItem
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai.model._openai_responses import model_usage_from_compact_response

    compaction_item = ResponseCompactionItem(
        id="comp_123",
        encrypted_content="encrypted_data_here",
        type="compaction",
    )

    response = CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[compaction_item],
        usage=ResponseUsage(
            input_tokens=125,
            output_tokens=50,
            total_tokens=175,
            input_tokens_details=InputTokensDetails(
                cached_tokens=15,
                cache_write_tokens=10,
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    usage = model_usage_from_compact_response(response)

    assert usage is not None
    assert usage.input_tokens == 100
    assert usage.input_tokens_cache_read == 15
    assert usage.input_tokens_cache_write == 10
    assert usage.output_tokens == 50
    assert usage.total_tokens == 175


def test_extract_compaction_from_content_data():
    """Test that compaction metadata is correctly extracted from ContentData."""
    from inspect_ai._util.content import ContentData, ContentText
    from inspect_ai.model._openai_responses import _extract_compaction_from_content_data

    # Test with compaction metadata
    content_with_compaction = [
        ContentText(text="Some text"),
        ContentData(
            data={
                "compaction_metadata": {
                    "type": "openai_compact",
                    "id": "comp_456",
                    "encrypted_content": "encrypted_stuff",
                }
            }
        ),
    ]

    result = _extract_compaction_from_content_data(content_with_compaction)
    assert result is not None
    assert result["type"] == "compaction"
    assert result["id"] == "comp_456"
    assert result["encrypted_content"] == "encrypted_stuff"


def test_extract_compaction_from_content_data_no_compaction():
    """Test that None is returned when no compaction metadata present."""
    from inspect_ai._util.content import ContentText
    from inspect_ai.model._openai_responses import _extract_compaction_from_content_data

    # Test without compaction metadata
    content_without_compaction = [
        ContentText(text="Some text"),
    ]

    result = _extract_compaction_from_content_data(content_without_compaction)
    assert result is None

    # Test with string content
    result = _extract_compaction_from_content_data("Just a string")
    assert result is None


def test_chat_messages_from_compact_response_mixed_items():
    """Test that chat_messages_from_compact_response handles mixed items correctly."""
    from openai.types.responses import (
        CompactedResponse,
        ResponseCompactionItem,
        ResponseOutputMessage,
        ResponseOutputText,
    )
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai._util.content import ContentData
    from inspect_ai.model._chat_message import ChatMessageAssistant, ChatMessageUser
    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # Create a CompactedResponse with compaction item followed by an output message
    compaction_item = ResponseCompactionItem(
        id="comp_123",
        encrypted_content="encrypted_data_here",
        type="compaction",
    )

    output_message = ResponseOutputMessage(
        id="msg_456",
        type="message",
        role="assistant",
        status="completed",
        content=[
            ResponseOutputText(
                type="output_text", text="Recent response", annotations=[]
            )
        ],
    )

    response = CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[compaction_item, output_message],
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    result = chat_messages_from_compact_response(response, model="codex-mini")

    # Verify we get two messages in order: compaction user message, then assistant message
    assert len(result) == 2

    # First message should be the compaction metadata
    assert isinstance(result[0], ChatMessageUser)
    content = result[0].content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentData)
    assert content[0].data["compaction_metadata"]["id"] == "comp_123"

    # Second message should be the assistant message with model and source set
    assert isinstance(result[1], ChatMessageAssistant)
    assert result[1].text == "Recent response"
    assert result[1].model == "codex-mini"
    assert result[1].source == "generate"


def test_chat_messages_from_compact_response_developer_and_user_messages():
    """Test that developer messages are stripped and user messages are preserved."""
    from openai.types.responses import (
        CompactedResponse,
        ResponseCompactionItem,
        ResponseOutputMessage,
        ResponseOutputText,
    )
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai._util.content import ContentData, ContentText
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # Create a compact response matching real API output:
    # developer message, user messages, then compaction item.
    # Use model_construct to bypass Pydantic validation since the SDK types
    # restrict role to Literal["assistant"], but the real API returns
    # developer/user roles in compact responses.
    developer_msg = ResponseOutputMessage.model_construct(
        id="msg_dev",
        type="message",
        role="developer",
        status="completed",
        content=[
            ResponseOutputText(
                type="output_text", text="You are a helpful assistant.", annotations=[]
            )
        ],
    )

    user_msg1 = ResponseOutputMessage.model_construct(
        id="msg_user1",
        type="message",
        role="user",
        status="completed",
        content=[
            ResponseOutputText(type="output_text", text="Hello there", annotations=[])
        ],
    )

    user_msg2 = ResponseOutputMessage.model_construct(
        id="msg_user2",
        type="message",
        role="user",
        status="completed",
        content=[
            ResponseOutputText(type="output_text", text="How are you?", annotations=[])
        ],
    )

    compaction_item = ResponseCompactionItem(
        id="comp_123",
        encrypted_content="encrypted_data_here",
        type="compaction",
    )

    response = CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[developer_msg, user_msg1, user_msg2, compaction_item],
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    result = chat_messages_from_compact_response(response)

    # Developer message should be stripped, user messages preserved,
    # compaction item becomes ContentData
    assert len(result) == 3

    # First two should be user messages
    assert isinstance(result[0], ChatMessageUser)
    assert isinstance(result[0].content, list)
    assert isinstance(result[0].content[0], ContentText)
    assert result[0].content[0].text == "Hello there"

    assert isinstance(result[1], ChatMessageUser)
    assert isinstance(result[1].content, list)
    assert isinstance(result[1].content[0], ContentText)
    assert result[1].content[0].text == "How are you?"

    # Last should be compaction metadata
    assert isinstance(result[2], ChatMessageUser)
    assert isinstance(result[2].content, list)
    assert isinstance(result[2].content[0], ContentData)
    assert result[2].content[0].data["compaction_metadata"]["id"] == "comp_123"


def _compact_response_with_user_items(items: list[Any]) -> Any:
    from openai.types.responses import (
        CompactedResponse,
        ResponseCompactionItem,
        ResponseOutputMessage,
    )
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    # model_construct because the SDK types restrict role to "assistant" and
    # content to output text/refusal, while the real compact endpoint echoes
    # user messages with their input_* items
    user_msg = ResponseOutputMessage.model_construct(
        id="msg_user", type="message", role="user", status="completed", content=items
    )
    return CompactedResponse(
        id="resp_abc",
        created_at=1234567890,
        object="response.compaction",
        output=[
            user_msg,
            ResponseCompactionItem(
                id="comp_123", encrypted_content="encrypted", type="compaction"
            ),
        ],
        usage=ResponseUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )


def test_chat_messages_from_compact_response_user_content_edge_cases() -> None:
    """Echoed user media with optional fields absent, a non-default detail, and a refusal."""
    from openai.types.responses import ResponseOutputRefusal, ResponseOutputText

    from inspect_ai._util.content import ContentDocument, ContentImage
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # the SDK parses input_image/input_file items as ResponseOutputText with the
    # real `type` and the other fields as extra attributes
    image_url = "data:image/png;base64,AAAA"
    file_data = "data:application/pdf;base64,BBBB"
    response = _compact_response_with_user_items(
        [
            ResponseOutputText.model_construct(
                type="input_image", image_url=image_url, detail="high"
            ),
            ResponseOutputText.model_construct(type="input_image", image_url=image_url),
            ResponseOutputText.model_construct(type="input_file", file_data=file_data),
            ResponseOutputRefusal(type="refusal", refusal="no"),
        ]
    )

    result = chat_messages_from_compact_response(response)

    message = result[0]
    assert isinstance(message, ChatMessageUser)
    assert message.content == [
        ContentImage(image=image_url, detail="high"),
        ContentImage(image=image_url),
        ContentDocument(document=file_data),
        ContentText(text="no", refusal=True),
    ]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        pytest.param(
            {"type": "input_audio", "data": "AAAA"}, "input_audio", id="audio"
        ),
        pytest.param(
            {"type": "input_image", "file_id": "file-1"},
            "image_url",
            id="image-file-id",
        ),
        pytest.param(
            {"type": "input_file", "file_id": "file-1"}, "file_data", id="file-id"
        ),
        pytest.param(
            {"type": "input_file", "file_url": "https://x/y.pdf"},
            "file_data",
            id="file-url",
        ),
    ],
)
def test_chat_messages_from_compact_response_user_unsupported_content(
    fields: dict[str, Any], message: str
) -> None:
    """Echoed user content Inspect cannot represent raises a clear error."""
    from openai.types.responses import ResponseOutputText

    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    response = _compact_response_with_user_items(
        [ResponseOutputText.model_construct(**fields)]
    )

    with pytest.raises(ValueError, match=message):
        chat_messages_from_compact_response(response)


def test_chat_messages_from_compact_response_mixed_roles():
    """Test compact response with developer, user, compaction, and assistant items."""
    from openai.types.responses import (
        CompactedResponse,
        ResponseCompactionItem,
        ResponseOutputMessage,
        ResponseOutputText,
    )
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
        ResponseUsage,
    )

    from inspect_ai._util.content import ContentData, ContentText
    from inspect_ai.model._chat_message import (
        ChatMessageAssistant,
        ChatMessageUser,
    )
    from inspect_ai.model._openai_responses import chat_messages_from_compact_response

    # Use model_construct for developer/user roles (see note in previous test)
    developer_msg = ResponseOutputMessage.model_construct(
        id="msg_dev",
        type="message",
        role="developer",
        status="completed",
        content=[
            ResponseOutputText(type="output_text", text="System prompt", annotations=[])
        ],
    )

    user_msg = ResponseOutputMessage.model_construct(
        id="msg_user",
        type="message",
        role="user",
        status="completed",
        content=[
            ResponseOutputText(type="output_text", text="User question", annotations=[])
        ],
    )

    compaction_item = ResponseCompactionItem(
        id="comp_456",
        encrypted_content="encrypted_stuff",
        type="compaction",
    )

    assistant_msg = ResponseOutputMessage(
        id="msg_asst",
        type="message",
        role="assistant",
        status="completed",
        content=[
            ResponseOutputText(
                type="output_text", text="Assistant reply", annotations=[]
            )
        ],
    )

    response = CompactedResponse(
        id="resp_xyz",
        created_at=1234567890,
        object="response.compaction",
        output=[developer_msg, user_msg, compaction_item, assistant_msg],
        usage=ResponseUsage(
            input_tokens=200,
            output_tokens=100,
            total_tokens=300,
            input_tokens_details=InputTokensDetails(
                cached_tokens=0, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
        ),
    )

    result = chat_messages_from_compact_response(response, model="gpt-4o")

    # developer stripped, user -> ChatMessageUser, compaction -> ContentData,
    # assistant -> ChatMessageAssistant
    assert len(result) == 3

    # User message
    assert isinstance(result[0], ChatMessageUser)
    assert isinstance(result[0].content, list)
    assert isinstance(result[0].content[0], ContentText)
    assert result[0].content[0].text == "User question"

    # Compaction metadata
    assert isinstance(result[1], ChatMessageUser)
    assert isinstance(result[1].content, list)
    assert isinstance(result[1].content[0], ContentData)
    assert result[1].content[0].data["compaction_metadata"]["id"] == "comp_456"

    # Assistant message
    assert isinstance(result[2], ChatMessageAssistant)
    assert result[2].text == "Assistant reply"
    assert result[2].model == "gpt-4o"
    assert result[2].source == "generate"


def test_phase_round_trip():
    """Test that the phase field from Codex models is preserved through round-trip."""
    # Create a message with phase stored in ContentText.internal
    message = ChatMessageAssistant(
        content=[
            ContentText(
                text="Working on it...",
                internal={MESSAGE_ID: "msg_1", MESSAGE_PHASE: "commentary"},
            ),
            ContentText(
                text="Here is the answer.",
                internal={MESSAGE_ID: "msg_2", MESSAGE_PHASE: "final_answer"},
            ),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)

    # Should produce two message items (different message IDs)
    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 2

    # First message should have phase="commentary"
    assert message_items[0]["phase"] == "commentary"
    assert message_items[0]["content"][0]["text"] == "Working on it..."

    # Second message should have phase="final_answer"
    assert message_items[1]["phase"] == "final_answer"
    assert message_items[1]["content"][0]["text"] == "Here is the answer."


def test_phase_round_trip_no_phase():
    """Test that messages without phase don't get a phase field."""
    message = ChatMessageAssistant(
        content=[
            ContentText(
                text="Hello",
                internal={MESSAGE_ID: "msg_1"},
            ),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)
    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 1
    assert "phase" not in message_items[0]


def test_phase_round_trip_mixed():
    """Test messages where some have phase and some don't."""
    message = ChatMessageAssistant(
        content=[
            ContentText(
                text="No phase here",
                internal={MESSAGE_ID: "msg_1"},
            ),
            ContentText(
                text="Has phase",
                internal={MESSAGE_ID: "msg_2", MESSAGE_PHASE: "commentary"},
            ),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)
    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 2

    # First message: no phase
    assert "phase" not in message_items[0]

    # Second message: has phase
    assert message_items[1]["phase"] == "commentary"


def test_phase_synthesis_final_answer_opt_in():
    """Test opt-in synthesis for assistant messages without tool calls."""
    message = ChatMessageAssistant(
        content=[ContentText(text="Here is the answer.")],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(
        message, synthesize_phase=True
    )
    message_items = [item for item in items if item.get("type") == "message"]

    assert len(message_items) == 1
    assert message_items[0]["phase"] == "final_answer"


def test_phase_synthesis_commentary_opt_in_for_tool_calls():
    """Test opt-in synthesis for assistant messages with tool calls."""
    from inspect_ai.tool._tool_call import ToolCall

    message = ChatMessageAssistant(
        content=[ContentText(text="I'll check that.")],
        tool_calls=[
            ToolCall(id="call_123", function="lookup", arguments={"query": "phase"})
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(
        message, synthesize_phase=True
    )
    message_items = [item for item in items if item.get("type") == "message"]

    assert len(message_items) == 1
    assert message_items[0]["phase"] == "commentary"


def test_phase_synthesis_preserves_explicit_phase():
    """Test phase synthesis doesn't overwrite existing phase metadata."""
    message = ChatMessageAssistant(
        content=[
            ContentText(
                text="Still working.",
                internal={MESSAGE_ID: "msg_1", MESSAGE_PHASE: "commentary"},
            )
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(
        message, synthesize_phase=True
    )
    message_items = [item for item in items if item.get("type") == "message"]

    assert len(message_items) == 1
    assert message_items[0]["phase"] == "commentary"


async def test_openai_responses_phase_model_arg():
    """Test responses_phase is an OpenAI model arg, not an SDK arg."""
    from inspect_ai.model._providers.openai import OpenAIAPI

    api = OpenAIAPI(
        "gpt-4o",
        api_key="test-key",
        responses_api=True,
        responses_phase=True,
    )
    try:
        assert api.responses_phase is True
        assert "responses_phase" not in api.model_args
    finally:
        await api.aclose()


def test_web_search_to_tool_use_handles_missing_action() -> None:
    """Ensure missing web search action does not break tool-use conversion."""
    from openai.types.responses import ResponseFunctionWebSearch

    from inspect_ai.model._openai_responses import web_search_to_tool_use

    web_search = ResponseFunctionWebSearch.model_construct(
        type="web_search_call",
        id="ws_missing_action",
        action=None,
        status="completed",
    )

    content = web_search_to_tool_use(web_search)

    assert content.tool_type == "web_search"
    assert content.id == "ws_missing_action"
    assert content.name == "search"
    assert json.loads(content.arguments) == {"type": "search", "query": ""}


def _make_mock_model_info():
    from unittest.mock import MagicMock

    model_info = MagicMock()
    model_info.has_reasoning_options.return_value = False
    model_info.reasoning_only_fallback.return_value = False
    model_info.replays_reasoning_text.return_value = False
    model_info.omits_empty_tool_call_text.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = False
    model_info.is_gpt_5_plus.return_value = False
    model_info.always_reasons.return_value = False
    model_info.reasons_by_default.return_value = False
    model_info.is_gpt_5_pro.return_value = False
    model_info.is_gpt_5_chat.return_value = False
    model_info.is_o_series.return_value = False
    model_info.is_o1.return_value = False
    model_info.is_o3_mini.return_value = False
    model_info.is_deep_research.return_value = False
    model_info.is_codex.return_value = False
    return model_info


def test_completion_params_overrides_store_when_computer_tool_and_store_not_true():
    from openai._types import NOT_GIVEN

    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._providers.openai_responses import (
        completion_params_responses,
    )

    params = completion_params_responses(
        "gpt-4o",
        model_info=_make_mock_model_info(),
        config=GenerateConfig(),
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        tools=True,
        tool_params=[],
        has_computer_tool=True,
    )
    assert "store" not in params or params["store"] is not False


def test_completion_params_no_error_when_computer_tool_and_store_true():
    from openai._types import NOT_GIVEN

    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._providers.openai_responses import (
        completion_params_responses,
    )

    # Should not raise
    params = completion_params_responses(
        "gpt-4o",
        model_info=_make_mock_model_info(),
        config=GenerateConfig(),
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=True,
        tools=True,
        tool_params=[],
        has_computer_tool=True,
    )
    assert "store" not in params or params["store"] is not False


@pytest.mark.parametrize(
    ("model_name", "config", "verbatim", "responses_store", "sent_as", "store"),
    [
        # the native computer tool is sent, and it requires store
        ("gpt-5.4", {}, False, None, "computer", None),
        # internal_tools=False keeps the tool a function: nothing requires store
        ("gpt-5.4", {"internal_tools": False}, False, None, "function", False),
        # a model without native computer use gets a function too
        ("gpt-5.1", {}, False, None, "function", False),
        # a verbatim function declaration is sent as given
        ("gpt-5.4", {}, True, None, "function", False),
        # the eval's own store setting stands when the tool is a function
        ("gpt-5.1", {}, False, False, "function", False),
    ],
    ids=["native", "internal-tools-off", "no-native-support", "verbatim", "store-off"],
)
async def test_store_is_forced_only_when_the_native_computer_tool_is_sent(
    model_name: str,
    config: dict[str, Any],
    verbatim: bool,
    responses_store: bool | None,
    sent_as: str,
    store: bool | None,
) -> None:
    """computer() overrides store only when it is sent as OpenAI's computer tool."""
    from unittest.mock import MagicMock

    from openai._types import NOT_GIVEN

    from inspect_ai.model._openai_responses import RESPONSES_VERBATIM
    from inspect_ai.model._providers.openai_responses import generate_responses
    from inspect_ai.model._providers.util.hooks import HttpxHooks
    from inspect_ai.tool._tool_params import ToolParams
    from inspect_ai.tool._tools._computer._computer import (
        _COMPUTER_TOOL_PARAMETERS,
        is_computer_tool_info,
    )
    from inspect_ai.util._json import JSONSchema

    function_declaration = {"type": "function", "name": "computer", "parameters": {}}
    computer = ToolInfo(
        name="computer",
        description="Use the computer.",
        parameters=ToolParams(
            properties={
                name: JSONSchema(type="string")
                for name in sorted(_COMPUTER_TOOL_PARAMETERS)
            }
        ),
        options={RESPONSES_VERBATIM: function_declaration} if verbatim else None,
    )
    assert is_computer_tool_info(computer)

    class _Sent(Exception):
        """Raised by the fake client once the request has been captured."""

    captured: dict[str, Any] = {}

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            captured.update(kwargs)
            raise _Sent()

    client: Any = SimpleNamespace(responses=_FakeResponses())
    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)
    model_info = _make_mock_model_info()
    model_info.is_latest.return_value = False
    model_info.has_reasoning_options.return_value = True

    with pytest.raises(_Sent):
        await generate_responses(
            client=client,
            http_hooks=http_hooks,
            model_name=model_name,
            input=[],
            tools=[computer],
            tool_choice="auto",
            config=GenerateConfig(**config),
            background=None,
            service_tier=None,
            prompt_cache_key=NOT_GIVEN,
            prompt_cache_retention=NOT_GIVEN,
            safety_identifier=NOT_GIVEN,
            responses_store=responses_store,
            synthesize_phase=False,
            model_info=model_info,
            batcher=None,
        )

    assert [tool["type"] for tool in captured["tools"]] == [sent_as]
    if store is None:
        # forced on: store is left to the API default and reasoning is replayed by id
        assert "store" not in captured
        assert "reasoning.encrypted_content" not in captured["include"]
    else:
        assert captured["store"] is store
        assert "reasoning.encrypted_content" in captured["include"]


def test_image_generation_round_trip():
    """Test that an image generation call round-trips through assistant message → input items."""
    from openai.types.responses.response_output_item import ImageGenerationCall

    from inspect_ai._util.content import ContentImage
    from inspect_ai.model._openai_responses import (
        _openai_input_items_from_chat_message_assistant,
        _process_response_output_items,
        init_sample_openai_assistant_internal,
    )

    init_sample_openai_assistant_internal()

    # Step 1: Model returns an image generation call
    b64_data = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    image_call = ImageGenerationCall(
        id="img_abc123",
        result=b64_data,
        status="completed",
        type="image_generation_call",
    )
    content, tool_calls, logprobs, has_tool_calls = _process_response_output_items(
        [image_call], []
    )

    # Verify the image was extracted as ContentImage
    assert len(content) == 1
    assert isinstance(content[0], ContentImage)
    assert content[0].image == f"data:image/png;base64,{b64_data}"

    # Step 2: Build an assistant message with the image content
    assistant_msg = ChatMessageAssistant(
        content=content,
        model="gpt-4o",
        source="generate",
    )

    # Step 3: Convert back to input items (simulating the next turn)
    input_items = _openai_input_items_from_chat_message_assistant(assistant_msg)

    # Verify the image is replayed as a user input_image message
    image_items = [item for item in input_items if item.get("type") == "message"]
    assert len(image_items) == 1
    assert image_items[0]["role"] == "user"
    img_content = image_items[0]["content"][0]
    assert img_content["type"] == "input_image"
    assert img_content["image_url"] == f"data:image/png;base64,{b64_data}"


def test_image_generation_round_trip_with_text():
    """Test round-trip when image is alongside text content."""
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText
    from openai.types.responses.response_output_item import ImageGenerationCall

    from inspect_ai._util.content import ContentImage, ContentText
    from inspect_ai.model._openai_responses import (
        _openai_input_items_from_chat_message_assistant,
        _process_response_output_items,
        init_sample_openai_assistant_internal,
    )

    init_sample_openai_assistant_internal()

    # Model returns text output + image generation call
    outputs = [
        ResponseOutputMessage(
            id="msg_001",
            type="message",
            role="assistant",
            status="completed",
            content=[
                ResponseOutputText(
                    type="output_text",
                    text="Here is the image you requested:",
                    annotations=[],
                )
            ],
        ),
        ImageGenerationCall(
            id="img_xyz",
            result="ZmFrZWltYWdl",
            status="completed",
            type="image_generation_call",
        ),
    ]
    content, tool_calls, logprobs, has_tool_calls = _process_response_output_items(
        outputs, []
    )

    # Should have text + image
    texts = [c for c in content if isinstance(c, ContentText)]
    images = [c for c in content if isinstance(c, ContentImage)]
    assert len(texts) >= 1
    assert len(images) == 1

    # Build assistant message and convert back
    assistant_msg = ChatMessageAssistant(
        content=content,
        model="gpt-4o",
        source="generate",
    )
    input_items = _openai_input_items_from_chat_message_assistant(assistant_msg)

    # Should have both an assistant message item and a user image message
    message_items = [item for item in input_items if item.get("type") == "message"]
    assistant_msgs = [m for m in message_items if m.get("role") == "assistant"]
    image_msgs = [
        m
        for m in message_items
        if m.get("role") == "user"
        and any(c.get("type") == "input_image" for c in m.get("content", []))
    ]
    assert len(assistant_msgs) >= 1
    assert len(image_msgs) == 1


def test_openai_responses_tools_deduplicates_image_modalities():
    """Multiple image entries should produce exactly one image_generation tool."""
    from inspect_ai.model._generate_config import GenerateConfig, ImageOutput
    from inspect_ai.model._openai_responses import openai_responses_tools

    config = GenerateConfig(
        modalities=[
            "image",
            ImageOutput(options={"openai": {"quality": "high", "size": "1024x1024"}}),
        ]
    )
    tools = openai_responses_tools([], "gpt-4o", config)
    image_tools = [t for t in tools if t["type"] == "image_generation"]
    assert len(image_tools) == 1
    # Should use the last ImageOutput's options
    assert image_tools[0]["quality"] == "high"
    assert image_tools[0]["size"] == "1024x1024"


def test_openai_responses_tools_image_modality():
    """Test that openai_responses_tools adds image_generation tool for image modality."""
    from inspect_ai.model._generate_config import GenerateConfig, ImageOutput
    from inspect_ai.model._openai_responses import openai_responses_tools

    # Simple "image" string modality
    config = GenerateConfig(modalities=["image"])
    tools = openai_responses_tools([], "gpt-4o", config)
    assert len(tools) == 1
    assert tools[0]["type"] == "image_generation"

    # ImageOutput with provider-specific options
    config = GenerateConfig(
        modalities=[
            ImageOutput(
                options={
                    "openai": {
                        "quality": "high",
                        "size": "1024x1024",
                        "background": "opaque",
                    }
                }
            )
        ]
    )
    tools = openai_responses_tools([], "gpt-4o", config)
    assert len(tools) == 1
    assert tools[0]["type"] == "image_generation"
    assert tools[0]["quality"] == "high"
    assert tools[0]["size"] == "1024x1024"
    assert tools[0]["background"] == "opaque"

    # No modalities → no image tool added
    config = GenerateConfig()
    tools = openai_responses_tools([], "gpt-4o", config)
    assert len(tools) == 0


def test_openai_responses_tools_regroups_namespace():
    """ToolInfos carrying RESPONSES_NAMESPACE are re-grouped into a NamespaceToolParam."""
    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._openai_responses import (
        RESPONSES_NAMESPACE,
        openai_responses_tools,
    )
    from inspect_ai.tool._tool_info import ToolInfo

    ns = ("multi_agent_v1", "Multi-agent orchestration tools")
    tools = openai_responses_tools(
        [
            ToolInfo(name="exec_command", description="exec"),
            ToolInfo(
                name="spawn_agent",
                description="spawn",
                options={RESPONSES_NAMESPACE: ns},
            ),
            ToolInfo(
                name="wait_agent",
                description="wait",
                options={RESPONSES_NAMESPACE: ns},
            ),
        ],
        "gpt-5",
        GenerateConfig(),
    )

    flat = [t for t in tools if t["type"] == "function"]
    assert len(flat) == 1
    assert flat[0]["name"] == "exec_command"

    namespaces = [t for t in tools if t["type"] == "namespace"]
    assert len(namespaces) == 1
    assert namespaces[0]["name"] == "multi_agent_v1"
    assert namespaces[0]["description"] == "Multi-agent orchestration tools"
    inner = list(namespaces[0]["tools"])
    assert [t["name"] for t in inner] == ["spawn_agent", "wait_agent"]
    assert all(t["type"] == "function" for t in inner)


def test_reasoning_only_fallback_enabled():
    """When fallback is enabled and content is reasoning-only, NO_CONTENT text is appended."""
    model_info = ModelInfo()  # default: has_reasoning_only_fallback() == True
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="Some reasoning", signature="r1"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message, model_info)

    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 1
    assert message_items[0]["content"][0]["text"] == NO_CONTENT


def test_reasoning_only_fallback_not_triggered_with_text():
    """Fallback does not trigger when there is real text content alongside reasoning."""
    model_info = ModelInfo()
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="Some reasoning", signature="r1"),
            ContentText(text="Real output"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message, model_info)

    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 1
    assert message_items[0]["content"][0]["text"] == "Real output"


def test_reasoning_only_fallback_not_triggered_without_model_info():
    """Fallback does not trigger when model_info is None."""
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="Some reasoning", signature="r1"),
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message)

    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 0


def test_reasoning_only_fallback_not_triggered_on_empty_content():
    """Fallback does not trigger on empty content list."""
    model_info = ModelInfo()
    message = ChatMessageAssistant(
        content=[],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message, model_info)

    assert len(items) == 0


def test_reasoning_only_fallback_not_triggered_with_tool_calls():
    """Fallback does not trigger when reasoning + tool calls but no text."""
    from inspect_ai.tool._tool_call import ToolCall

    model_info = ModelInfo()
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="Let me call the tool", signature="r1"),
        ],
        tool_calls=[
            ToolCall(
                id="call_123",
                function="submit",
                arguments={"answer": "42"},
                type="function",
            )
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(message, model_info)

    message_items = [item for item in items if item.get("type") == "message"]
    assert len(message_items) == 0


def _reasoning_items(model_info: ModelInfo | None, reasoning: ContentReasoning) -> Any:
    message = ChatMessageAssistant(
        content=[reasoning, ContentText(text="Answer.")],
        model="test",
        source="generate",
    )
    items = _openai_input_items_from_chat_message_assistant(message, model_info)
    return [item for item in items if item.get("type") == "reasoning"]


def test_reasoning_text_replayed_as_content_when_enabled():
    """Readable reasoning with no encrypted content is sent back as content."""
    [item] = _reasoning_items(
        ModelInfo(replays_reasoning_text=True),
        ContentReasoning(reasoning="Because.", signature="r1"),
    )
    assert item["content"] == [{"type": "reasoning_text", "text": "Because."}]
    assert item["encrypted_content"] is None


def test_reasoning_text_not_replayed_by_default():
    """OpenAI rejects reasoning content, so readable text is not sent by default."""
    [item] = _reasoning_items(
        ModelInfo(), ContentReasoning(reasoning="Because.", signature="r1")
    )
    assert item["content"] == []


def test_reasoning_text_not_replayed_with_encrypted_content():
    """Encrypted reasoning replays via encrypted_content only."""
    [item] = _reasoning_items(
        ModelInfo(replays_reasoning_text=True),
        ContentReasoning(reasoning="opaque", summary="Summary.", redacted=True),
    )
    assert item["content"] == []
    assert item["encrypted_content"] == "opaque"


def _tool_call_message_items(model_info: ModelInfo) -> Any:
    from inspect_ai.tool._tool_call import ToolCall

    message = ChatMessageAssistant(
        content=[ContentText(text="", internal={MESSAGE_ID: "msg_1"})],
        tool_calls=[ToolCall(id="call_1", function="get_weather", arguments={})],
        model="test",
        source="generate",
    )
    items = _openai_input_items_from_chat_message_assistant(message, model_info)
    return [item for item in items if item.get("type") == "message"]


def test_empty_model_text_with_tool_calls_replayed_by_default():
    [item] = _tool_call_message_items(ModelInfo())
    assert item["content"][0]["text"] == ""


def test_empty_model_text_with_tool_calls_omitted_when_enabled():
    assert _tool_call_message_items(ModelInfo(omits_empty_tool_call_text=True)) == []


def _todo_write_tool_info():
    from inspect_ai.tool._tool_def import ToolDef
    from inspect_ai.tool._tool_info import ToolInfo
    from inspect_ai.tool._tools._todo_write import todo_write

    td = ToolDef(todo_write())
    return ToolInfo(name=td.name, description=td.description, parameters=td.parameters)


def _update_plan_tool_info():
    from inspect_ai.tool._tool_def import ToolDef
    from inspect_ai.tool._tool_info import ToolInfo
    from inspect_ai.tool._tools._update_plan import update_plan

    td = ToolDef(update_plan())
    return ToolInfo(name=td.name, description=td.description, parameters=td.parameters)


def test_should_swap_todo_write_gating():
    """The single gate: swap only when not opted out, todo_write present, no update_plan."""
    from inspect_ai.model._openai_responses import should_swap_todo_write

    todo = _todo_write_tool_info()
    update_plan = _update_plan_tool_info()
    assert should_swap_todo_write([todo], GenerateConfig()) is True
    assert should_swap_todo_write([todo], GenerateConfig(internal_tools=False)) is False
    # collision with first-party update_plan -> don't swap
    assert should_swap_todo_write([todo, update_plan], GenerateConfig()) is False
    # no todo_write -> nothing to swap
    assert should_swap_todo_write([update_plan], GenerateConfig()) is False


def test_non_canonical_todo_write_not_swapped():
    """A tool merely sharing the todo_write name (different schema) must not be swapped."""
    from inspect_ai.model._openai_responses import (
        _process_response_output_items,
        should_swap_todo_write,
        substitute_update_plan_tools,
    )
    from inspect_ai.tool._tool_info import ToolInfo, ToolParams
    from inspect_ai.util._json import JSONSchema

    fake = ToolInfo(
        name="todo_write",
        description="custom",
        parameters=ToolParams(properties={"value": JSONSchema(type="string")}),
    )

    # not gated as swappable, and substitution leaves it (schema) intact
    assert should_swap_todo_write([fake], GenerateConfig()) is False
    assert substitute_update_plan_tools([fake], False) == [fake]

    # an update_plan call is NOT hijacked into this tool
    from openai.types.responses import ResponseFunctionToolCall

    outputs = [
        ResponseFunctionToolCall(
            id="fc_fake",
            call_id="call_fake",
            name="update_plan",
            arguments=json.dumps({"plan": [{"step": "x", "status": "pending"}]}),
            type="function_call",
        )
    ]
    _, tool_calls, _, _ = _process_response_output_items(outputs, [fake])
    assert tool_calls[0].function == "update_plan"


def test_superset_todo_write_not_swapped():
    """A todo_write whose schema is a superset of canonical (extra fields) is not swapped."""
    import copy

    from inspect_ai.model._openai_responses import should_swap_todo_write
    from inspect_ai.tool._tool_info import ToolInfo, ToolParams
    from inspect_ai.util._json import JSONSchema, json_schema_dump

    canonical = _todo_write_tool_info()
    params = ToolParams.model_validate(
        copy.deepcopy(json_schema_dump(canonical.parameters))
    )
    params.properties["project"] = JSONSchema(type="string")
    params.required = list(params.required) + ["project"]
    superset = ToolInfo(name="todo_write", description="x", parameters=params)

    assert should_swap_todo_write([superset], GenerateConfig()) is False


def test_todo_write_with_description_param_not_swapped():
    """An extra parameter literally named `description` must not be mistaken for metadata."""
    import copy

    from inspect_ai.model._openai_responses import should_swap_todo_write
    from inspect_ai.tool._tool_info import ToolInfo, ToolParams
    from inspect_ai.util._json import JSONSchema, json_schema_dump

    canonical = _todo_write_tool_info()
    params = ToolParams.model_validate(
        copy.deepcopy(json_schema_dump(canonical.parameters))
    )
    # an extra (optional) top-level parameter whose name collides with schema metadata
    params.properties["description"] = JSONSchema(type="string", description="extra")
    with_desc_param = ToolInfo(name="todo_write", description="x", parameters=params)

    assert should_swap_todo_write([with_desc_param], GenerateConfig()) is False


def test_redescribed_todo_write_still_swapped():
    """A structurally identical todo_write with a customized description still swaps."""
    from inspect_ai.model._openai_responses import should_swap_todo_write

    canonical = _todo_write_tool_info()
    redescribed = canonical.model_copy(deep=True)
    redescribed.description = "a customized description"
    redescribed.parameters.properties["todos"].description = "custom"
    assert should_swap_todo_write([redescribed], GenerateConfig()) is True


def test_outbound_substitutes_update_plan():
    """When swapping, todo_write is sent as update_plan with the native plan/step schema."""
    from inspect_ai.model._openai_responses import (
        openai_responses_tools,
        should_swap_todo_write,
        substitute_update_plan_tools,
    )

    todo = _todo_write_tool_info()
    config = GenerateConfig()
    wire = substitute_update_plan_tools([todo], should_swap_todo_write([todo], config))
    params = openai_responses_tools(wire, "gpt-5", config)
    names = [p["name"] for p in params if p.get("type") == "function"]
    assert names == ["update_plan"]
    update_plan_param = next(p for p in params if p["name"] == "update_plan")
    props = update_plan_param["parameters"]["properties"]
    assert "plan" in props and "todos" not in props
    assert "step" in props["plan"]["items"]["properties"]


def test_todo_write_does_not_force_responses_routing():
    """Fix: todo_write must not count as a native tool (else it would force Responses API)."""
    from inspect_ai.model._openai_responses import is_native_tool_configured

    todo = _todo_write_tool_info()
    assert is_native_tool_configured([todo], "gpt-5", GenerateConfig()) is False


def test_update_plan_args_round_trip():
    from inspect_ai.model._openai_responses import (
        _update_plan_args_from_inspect,
        _update_plan_args_to_inspect,
    )

    model_args = {
        "plan": [
            {"step": "first", "status": "completed"},
            {"step": "second", "status": "in_progress"},
        ],
        "explanation": "because",
    }
    inspect_args = _update_plan_args_to_inspect(model_args)
    assert inspect_args == {
        "todos": [
            {"content": "first", "status": "completed"},
            {"content": "second", "status": "in_progress"},
        ],
        "explanation": "because",
    }
    # round trips back to update_plan shape
    assert _update_plan_args_from_inspect(inspect_args) == model_args


def test_update_plan_args_edge_cases():
    from inspect_ai.model._openai_responses import (
        _update_plan_args_from_inspect,
        _update_plan_args_to_inspect,
    )

    # empty / missing list and absent explanation
    assert _update_plan_args_to_inspect({"plan": []}) == {"todos": []}
    assert _update_plan_args_to_inspect({}) == {"todos": []}
    assert _update_plan_args_from_inspect({"todos": []}) == {"plan": []}
    assert _update_plan_args_from_inspect({}) == {"plan": []}


def test_update_plan_response_parsing():
    """An update_plan tool call is parsed back to a todo_write ToolCall when present."""
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._openai_responses import _process_response_output_items

    info = _todo_write_tool_info()
    outputs = [
        ResponseFunctionToolCall(
            id="fc_1",
            call_id="call_1",
            name="update_plan",
            arguments=json.dumps(
                {"plan": [{"step": "do it", "status": "pending"}], "explanation": "go"}
            ),
            type="function_call",
        )
    ]
    _, tool_calls, _, has_tool_calls = _process_response_output_items(outputs, [info])
    assert has_tool_calls
    assert len(tool_calls) == 1
    assert tool_calls[0].function == "todo_write"
    assert tool_calls[0].arguments == {
        "todos": [{"content": "do it", "status": "pending"}],
        "explanation": "go",
    }


def test_update_plan_response_parsing_untouched_without_todo_write():
    """update_plan is left alone if no todo_write tool is present (user's own tool)."""
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._openai_responses import _process_response_output_items
    from inspect_ai.tool._tool_info import ToolInfo, ToolParams

    other = ToolInfo(name="update_plan", description="x", parameters=ToolParams())
    outputs = [
        ResponseFunctionToolCall(
            id="fc_2",
            call_id="call_2",
            name="update_plan",
            arguments=json.dumps({"plan": []}),
            type="function_call",
        )
    ]
    _, tool_calls, _, _ = _process_response_output_items(outputs, [other])
    assert tool_calls[0].function == "update_plan"


def test_update_plan_response_parsing_collision_routes_to_real_tool():
    """With both tools present, an update_plan call routes to the real update_plan."""
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._openai_responses import _process_response_output_items

    tools = [_todo_write_tool_info(), _update_plan_tool_info()]
    outputs = [
        ResponseFunctionToolCall(
            id="fc_3",
            call_id="call_3",
            name="update_plan",
            arguments=json.dumps({"plan": [{"step": "x", "status": "pending"}]}),
            type="function_call",
        )
    ]
    _, tool_calls, _, _ = _process_response_output_items(outputs, tools)
    assert tool_calls[0].function == "update_plan"
    # not remapped to todo_write's field names
    assert "plan" in tool_calls[0].arguments


def test_update_plan_response_parsing_malformed_args_reports_error():
    """Fix: malformed update_plan args surface a parse error, not a silent empty plan."""
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._openai_responses import _process_response_output_items

    info = _todo_write_tool_info()
    outputs = [
        ResponseFunctionToolCall(
            id="fc_4",
            call_id="call_4",
            name="update_plan",
            arguments='{"plan": [bad json',
            type="function_call",
        )
    ]
    _, tool_calls, _, _ = _process_response_output_items(outputs, [info])
    assert tool_calls[0].function == "todo_write"
    assert tool_calls[0].parse_error is not None
    assert tool_calls[0].arguments == {}


def _todo_write_assistant_message(call_id: str):
    from inspect_ai.tool._tool_call import ToolCall

    return ChatMessageAssistant(
        content="",
        tool_calls=[
            ToolCall(
                id=call_id,
                function="todo_write",
                arguments={
                    "todos": [{"content": "do it", "status": "pending"}],
                    "explanation": "go",
                },
                type="function",
            )
        ],
        model="test",
        source="generate",
    )


def test_update_plan_replay_reconstruction():
    """When swapping, a todo_write call replays as an update_plan function_call."""
    from inspect_ai.model._openai_responses import (
        _openai_input_items_from_chat_message_assistant,
    )

    message = _todo_write_assistant_message("call_replay_swap")
    items = _openai_input_items_from_chat_message_assistant(
        message, swap_todo_write=True
    )
    calls = [item for item in items if item.get("type") == "function_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "update_plan"
    assert json.loads(calls[0]["arguments"]) == {
        "plan": [{"step": "do it", "status": "pending"}],
        "explanation": "go",
    }


def test_update_plan_replay_opt_out_keeps_todo_write():
    """Fix: with the swap off, replay keeps todo_write (no update_plan leaks in)."""
    from inspect_ai.model._openai_responses import (
        _openai_input_items_from_chat_message_assistant,
    )

    message = _todo_write_assistant_message("call_replay_optout")
    # default swap_todo_write=False
    items = _openai_input_items_from_chat_message_assistant(message)
    calls = [item for item in items if item.get("type") == "function_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "todo_write"
    assert "todos" in json.loads(calls[0]["arguments"])


def test_tool_choice_maps_forced_todo_write():
    """Forced tool_choice tracks the wire name: update_plan when swapped, else todo_write."""
    from inspect_ai.model._openai_responses import (
        openai_responses_tool_choice,
        openai_responses_tools,
        should_swap_todo_write,
        substitute_update_plan_tools,
    )
    from inspect_ai.tool import ToolFunction

    todo = _todo_write_tool_info()

    # swap active -> forced todo_write is sent as update_plan
    config = GenerateConfig()
    wire = substitute_update_plan_tools([todo], should_swap_todo_write([todo], config))
    params = openai_responses_tools(wire, "gpt-5", config)
    tc = openai_responses_tool_choice(ToolFunction(name="todo_write"), params)
    assert tc["type"] == "function" and tc["name"] == "update_plan"

    # opt-out -> forced todo_write stays todo_write
    config = GenerateConfig(internal_tools=False)
    wire = substitute_update_plan_tools([todo], should_swap_todo_write([todo], config))
    params = openai_responses_tools(wire, "gpt-5", config)
    tc = openai_responses_tool_choice(ToolFunction(name="todo_write"), params)
    assert tc["name"] == "todo_write"


@skip_if_no_openai
def test_update_plan_live_round_trip():
    """Live: the tool is sent to OpenAI as update_plan and the call maps back to todo_write.

    Inspects the outbound ModelEvent.call.request to confirm the wire tool name/schema,
    then the returned call to confirm the reverse mapping. Forcing tool_choice also
    exercises the tool_choice name mapping end-to-end.
    """
    from inspect_ai.event._model import ModelEvent
    from inspect_ai.tool import ToolFunction
    from inspect_ai.tool._tools._todo_write import todo_write

    log = eval(
        Task(
            dataset=[
                Sample(
                    input=(
                        "Use your planning tool to lay out the steps for building a "
                        "small command-line todo application."
                    )
                )
            ],
            solver=[
                use_tools(todo_write(), tool_choice=ToolFunction(name="todo_write")),
                # "none" => single generation, no forced-tool loop
                generate(tool_calls="none"),
            ],
        ),
        model=get_responses_model(),
    )[0]
    assert log.status == "success"
    assert log.samples

    model_event = next(e for e in log.samples[0].events if isinstance(e, ModelEvent))

    # the raw tool definition sent to OpenAI is named update_plan (not todo_write)
    request_tools = model_event.call.request["tools"]
    tool_names = [tool["name"] for tool in request_tools]
    assert "update_plan" in tool_names
    assert "todo_write" not in tool_names
    update_plan_tool = next(t for t in request_tools if t["name"] == "update_plan")
    assert "plan" in update_plan_tool["parameters"]["properties"]
    assert (
        "step"
        in update_plan_tool["parameters"]["properties"]["plan"]["items"]["properties"]
    )

    # the returned tool call is mapped back to todo_write with inspect's field names
    tool_calls = model_event.output.message.tool_calls or []
    todo_call = next((c for c in tool_calls if c.function == "todo_write"), None)
    assert todo_call is not None, "expected a todo_write tool call"
    todos = todo_call.arguments.get("todos")
    assert isinstance(todos, list) and len(todos) > 0
    assert "content" in todos[0]
    assert "status" in todos[0]


def test_tool_call_replay_drops_empty_text_after_reasoning():
    """Empty text after smuggled reasoning should not replay as an output message."""
    from inspect_ai.tool._tool_call import ToolCall

    message = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="encrypted reasoning",
                redacted=True,
                signature="rs_123",
            ),
            ContentText(text=""),
        ],
        tool_calls=[
            ToolCall(
                id="call_123",
                function="submit",
                arguments={"answer": "42"},
                type="function",
            )
        ],
        model="test",
        source="generate",
    )

    items = _openai_input_items_from_chat_message_assistant(
        message, ModelInfo(), synthesize_phase=True
    )

    assert [item.get("type") for item in items] == ["reasoning", "function_call"]
    assert items[0]["encrypted_content"] == "encrypted reasoning"
    assert items[1]["call_id"] == "call_123"


def test_visible_cot_encrypted_content_survives_bridge_round_trip():
    """Visible-CoT reasoning keeps its encrypted_content through the agent bridge.

    A non-redacted reasoning block carries readable CoT plus an encrypted blob
    stashed in `internal`. The bridge serializes it to a <think> tag, the scaffold
    echoes that text back, and the bridge parses it again. The blob must survive
    that text round-trip (in `internal`) and replay upstream as an input reasoning
    item with empty `content` and the blob in `encrypted_content`.
    """
    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._openai_responses import REASONING_ENCRYPTED_CONTENT
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    blob = "gAAAAAB-encrypted-reasoning-blob"

    original = ContentReasoning(
        reasoning="visible chain of thought",
        summary="short summary",
        signature="rs_abc",
        redacted=False,
        internal={REASONING_ENCRYPTED_CONTENT: blob},
    )

    # Bridge -> scaffold (assistant text) -> scaffold echoes it back as input.
    think_tag = reasoning_to_think_tag(original)
    responses_input = [
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": think_tag, "annotations": []}],
        }
    ]

    messages = messages_from_responses_input(responses_input, tools=[])
    parsed_reasonings = [
        c
        for m in messages
        for c in (m.content if isinstance(m.content, list) else [])
        if isinstance(c, ContentReasoning)
    ]
    assert len(parsed_reasonings) == 1
    parsed = parsed_reasonings[0]

    # The bridge parse must preserve the encrypted blob in `internal`.
    assert isinstance(parsed.internal, dict)
    assert parsed.internal.get(REASONING_ENCRYPTED_CONTENT) == blob

    # Upstream replay: empty content (API rejects non-empty), blob round-tripped.
    items = _openai_input_items_from_chat_message_assistant(
        ChatMessageAssistant(content=[parsed], model="test", source="generate")
    )
    reasoning_items = [item for item in items if item.get("type") == "reasoning"]
    assert len(reasoning_items) == 1
    assert reasoning_items[0]["content"] == []
    assert reasoning_items[0]["encrypted_content"] == blob


# -- Stream observer reporting (on_stream) -------------------------------------


class _StreamCollector:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def __call__(self, event: Any) -> None:
        self.events.append(event)


async def test_responses_stream_reports_deltas() -> None:
    """The responses streaming path reports deltas and returns the terminal response."""
    from openai.types.responses import (
        Response,
        ResponseCompletedEvent,
        ResponseFunctionCallArgumentsDeltaEvent,
        ResponseFunctionToolCall,
        ResponseOutputItemAddedEvent,
        ResponseReasoningSummaryTextDeltaEvent,
        ResponseTextDeltaEvent,
    )

    from inspect_ai.model._providers.openai_responses import (
        _generate_responses_stream,
    )

    final = Response.model_validate(
        dict(
            id="resp_1",
            created_at=0,
            model="gpt-5",
            object="response",
            output=[],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
            usage=dict(
                input_tokens=1,
                input_tokens_details=dict(cache_write_tokens=0, cached_tokens=0),
                output_tokens=7,
                output_tokens_details=dict(reasoning_tokens=2),
                total_tokens=8,
            ),
        )
    )

    events = [
        ResponseReasoningSummaryTextDeltaEvent(
            delta="hmm",
            item_id="rs_1",
            output_index=0,
            sequence_number=0,
            summary_index=0,
            type="response.reasoning_summary_text.delta",
        ),
        ResponseTextDeltaEvent(
            content_index=0,
            delta="hel",
            item_id="msg_1",
            logprobs=[],
            output_index=0,
            sequence_number=1,
            type="response.output_text.delta",
        ),
        # announces the function call so argument fragments can be attributed
        ResponseOutputItemAddedEvent(
            item=ResponseFunctionToolCall(
                id="fc_1",
                call_id="call_1",
                name="bash",
                arguments="",
                type="function_call",
            ),
            output_index=1,
            sequence_number=2,
            type="response.output_item.added",
        ),
        ResponseFunctionCallArgumentsDeltaEvent(
            delta="{",
            item_id="fc_1",
            output_index=1,
            sequence_number=3,
            type="response.function_call_arguments.delta",
        ),
        ResponseCompletedEvent(
            response=final,
            sequence_number=4,
            type="response.completed",
        ),
    ]

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for event in events:
                    yield event

            return gen()

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            assert kwargs.get("stream") is True
            return _FakeStream()

    fake_client: Any = SimpleNamespace(responses=_FakeResponses())

    collector = _StreamCollector()
    observer = ModelStreamObserver("test", collector)
    with model_stream_observer(observer):
        result = await _generate_responses_stream(
            fake_client, dict(model="gpt-5", stream=True)
        )

    assert result is final
    assert [type(e) for e in collector.events] == [
        StreamReasoningEvent,
        StreamTextEvent,
        StreamToolCallEvent,
    ]
    assert collector.events[0].reasoning == "hmm"
    assert collector.events[1].text == "hel"
    tool_event = collector.events[2]
    assert tool_event.id == "call_1"
    assert tool_event.function == "bash"
    assert tool_event.arguments == "{"
    # the terminal event reported cumulative output tokens
    assert observer._tokens_current == 7


async def test_responses_stream_gated_without_on_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an on_stream consumer only heartbeat/usage progress runs.

    Explicit streaming=true callers stream without asking for stream events,
    so delta construction (on_stream support code) must not run for them.
    """
    from openai.types.responses import (
        Response,
        ResponseCompletedEvent,
        ResponseTextDeltaEvent,
    )

    import inspect_ai.model._providers.openai_responses as responses_module
    from inspect_ai.model._providers.openai_responses import (
        _generate_responses_stream,
    )

    async def fail(delta: object) -> None:
        raise AssertionError("delta reported without an on_stream consumer")

    monkeypatch.setattr(responses_module, "report_model_stream_delta", fail)

    final = Response.model_validate(
        dict(
            id="resp_1",
            created_at=0,
            model="gpt-5",
            object="response",
            output=[],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
            usage=dict(
                input_tokens=1,
                input_tokens_details=dict(cache_write_tokens=0, cached_tokens=0),
                output_tokens=7,
                output_tokens_details=dict(reasoning_tokens=2),
                total_tokens=8,
            ),
        )
    )
    events = [
        ResponseTextDeltaEvent(
            content_index=0,
            delta="hel",
            item_id="msg_1",
            logprobs=[],
            output_index=0,
            sequence_number=0,
            type="response.output_text.delta",
        ),
        ResponseCompletedEvent(
            response=final, sequence_number=1, type="response.completed"
        ),
    ]

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for event in events:
                    yield event

            return gen()

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            return _FakeStream()

    fake_client: Any = SimpleNamespace(responses=_FakeResponses())

    observer = ModelStreamObserver("test", None)
    with model_stream_observer(observer):
        result = await _generate_responses_stream(
            fake_client, dict(model="gpt-5", stream=True)
        )

    # the terminal response and its usage progress are unaffected
    assert result is final
    assert observer._tokens_current == 7


async def test_responses_streaming_logged_in_model_call() -> None:
    """Streaming injects stream=True into the request before the ModelCall snapshot.

    Goes through generate_responses() to verify the logged request matches
    the wire request on the streaming path.
    """
    from unittest.mock import MagicMock

    from openai._types import NOT_GIVEN
    from openai.types.responses import Response, ResponseCompletedEvent

    from inspect_ai.model._providers.openai_responses import generate_responses
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    final = Response.model_validate(
        dict(
            id="resp_1",
            created_at=0,
            model="gpt-5",
            object="response",
            output=[],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
        )
    )
    events = [
        ResponseCompletedEvent(
            response=final, sequence_number=0, type="response.completed"
        )
    ]

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for event in events:
                    yield event

            return gen()

    captured: dict[str, Any] = {}

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return _FakeStream()

    client: Any = SimpleNamespace(responses=_FakeResponses())

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    model_info = MagicMock()
    model_info.is_o_series.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = False

    result = await generate_responses(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-5",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        background=None,
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        synthesize_phase=False,
        model_info=model_info,
        batcher=None,
        streaming=True,
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert isinstance(output, ModelOutput)
    assert captured["stream"] is True
    # the logged request matches what was sent on the wire
    assert model_call.request["stream"] is True


async def test_responses_streaming_converts_mid_stream_safeguard_block() -> None:
    """A safeguard block the SDK raises mid-stream as a plain APIError becomes content_filter."""
    from unittest.mock import MagicMock

    import httpx2
    from openai import APIError
    from openai._types import NOT_GIVEN
    from openai.types.responses import Response, ResponseCreatedEvent

    from inspect_ai.model._providers.openai_responses import generate_responses
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    created = ResponseCreatedEvent(
        type="response.created",
        response=Response.model_construct(
            id="resp_stream_api_error",
            created_at=0.0,
            model="gpt-5",
            object="response",
            output=[],
            tools=[],
            status="in_progress",
        ),
        sequence_number=0,
    )
    error = APIError(
        message="Your prompt was blocked by our content policy.",
        request=httpx2.Request(method="POST", url="https://example.com"),
        body=dict(
            message="Your prompt was blocked by our content policy.",
            type="invalid_request_error",
            code="content_policy_violation",
        ),
    )

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                yield created
                raise error

            return gen()

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            return _FakeStream()

    client: Any = SimpleNamespace(responses=_FakeResponses())

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    model_info = MagicMock()
    model_info.is_o_series.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = False

    result = await generate_responses(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-5",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        background=None,
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        synthesize_phase=False,
        model_info=model_info,
        batcher=None,
        streaming=True,
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert isinstance(output, ModelOutput)
    assert output.choices[0].stop_reason == "content_filter"
    assert "blocked" in output.completion
    assert output.response_id == "resp_stream_api_error"
    assert model_call.error is True


@pytest.mark.parametrize("before_error", [None, "text_delta", "reasoning_item"])
async def test_responses_streaming_converts_error_event_safeguard_block(
    before_error: str | None,
) -> None:
    """A safeguard block delivered as a ResponseErrorEvent becomes content_filter.

    Error events with the documented responses shape are yielded by the SDK as
    `ResponseErrorEvent` (rather than raised as `APIError`) and re-raised by
    inspect as `OpenAIResponseError`; recognized block codes must convert the
    same way as the non-streaming 400 path. The output is a rejection only
    when no output (a delta, or an announced item even without text) came
    before the error.
    """
    from unittest.mock import MagicMock

    from openai._types import NOT_GIVEN
    from openai.types.responses import (
        Response,
        ResponseCreatedEvent,
        ResponseErrorEvent,
        ResponseInProgressEvent,
        ResponseOutputItemAddedEvent,
        ResponseReasoningItem,
        ResponseTextDeltaEvent,
    )

    from inspect_ai.model._providers.openai_responses import generate_responses
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    events: list[Any] = [
        ResponseCreatedEvent(
            type="response.created",
            response=Response.model_construct(
                id="resp_stream_blocked",
                created_at=0.0,
                model="gpt-5",
                object="response",
                output=[],
                tools=[],
                status="in_progress",
            ),
            sequence_number=0,
        ),
        ResponseErrorEvent(
            type="error",
            code="content_policy_violation",
            message="Your prompt was blocked by our content policy.",
            param=None,
            sequence_number=1,
        ),
    ]
    in_progress = ResponseInProgressEvent.model_construct(
        type="response.in_progress",
        response=events[0].response,
        sequence_number=0,
    )
    if before_error == "text_delta":
        events.insert(
            1,
            ResponseTextDeltaEvent(
                content_index=0,
                delta="par",
                item_id="msg_1",
                logprobs=[],
                output_index=0,
                sequence_number=0,
                type="response.output_text.delta",
            ),
        )
    elif before_error == "reasoning_item":
        events.insert(
            1,
            ResponseOutputItemAddedEvent(
                item=ResponseReasoningItem(id="rs_1", summary=[], type="reasoning"),
                output_index=0,
                sequence_number=0,
                type="response.output_item.added",
            ),
        )
    events.insert(1, in_progress)

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for event in events:
                    yield event

            return gen()

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            return _FakeStream()

    client: Any = SimpleNamespace(responses=_FakeResponses())

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    model_info = MagicMock()
    model_info.is_o_series.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = False

    result = await generate_responses(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-5",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        background=None,
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        synthesize_phase=False,
        model_info=model_info,
        batcher=None,
        streaming=True,
    )
    assert isinstance(result, tuple)
    output, model_call = result
    assert isinstance(output, ModelOutput)
    assert output.choices[0].stop_reason == "content_filter"
    assert "blocked" in output.completion
    assert output.response_id == "resp_stream_blocked"
    assert model_call.error is True
    assert output._rejection is (before_error is None)


async def _generate_responses_from_events(events: list[Any]) -> Any:
    """Run a streamed generate_responses() whose stream yields `events`."""
    from unittest.mock import MagicMock

    from openai._types import NOT_GIVEN

    from inspect_ai.model._providers.openai_responses import generate_responses
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for event in events:
                    yield event

            return gen()

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> Any:
            return _FakeStream()

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)
    model_info = MagicMock()
    model_info.is_o_series.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = False

    client: Any = SimpleNamespace(responses=_FakeResponses())
    return await generate_responses(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-5",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        background=None,
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        synthesize_phase=False,
        model_info=model_info,
        batcher=None,
        streaming=True,
    )


@pytest.mark.parametrize("before_failed", ["bookkeeping", "text_delta", "usage"])
async def test_responses_streaming_failed_response_rejection_and_usage(
    before_failed: str,
) -> None:
    """A stream ending in `response.failed` keeps the output seen before it, and carries the failed response's usage and serving model."""
    from openai.types.responses import (
        Response,
        ResponseCreatedEvent,
        ResponseError,
        ResponseFailedEvent,
        ResponseInProgressEvent,
        ResponseQueuedEvent,
        ResponseTextDeltaEvent,
        ResponseUsage,
    )

    def response(status: str, **fields: Any) -> Response:
        values: dict[str, Any] = dict(
            id="resp_failed",
            created_at=0.0,
            model="gpt-5",
            object="response",
            output=[],
            tools=[],
            status=status,
        )
        return Response.model_construct(**(values | fields))

    events: list[Any] = [
        ResponseCreatedEvent.model_construct(
            type="response.created", response=response("queued"), sequence_number=0
        ),
        ResponseQueuedEvent.model_construct(
            type="response.queued", response=response("queued"), sequence_number=1
        ),
        ResponseInProgressEvent.model_construct(
            type="response.in_progress",
            response=response("in_progress"),
            sequence_number=2,
        ),
    ]
    if before_failed == "text_delta":
        events.append(
            ResponseTextDeltaEvent(
                content_index=0,
                delta="par",
                item_id="msg_1",
                logprobs=[],
                output_index=0,
                sequence_number=3,
                type="response.output_text.delta",
            )
        )
    usage = (
        ResponseUsage.model_validate(
            dict(
                input_tokens=10,
                input_tokens_details=dict(cache_write_tokens=0, cached_tokens=0),
                output_tokens=3,
                output_tokens_details=dict(reasoning_tokens=0),
                total_tokens=13,
            )
        )
        if before_failed == "usage"
        else None
    )
    # the failed response has no output items, and usage only in one case
    events.append(
        ResponseFailedEvent.model_construct(
            type="response.failed",
            response=response(
                "failed",
                usage=usage,
                error=ResponseError.model_construct(
                    code="content_policy_violation",
                    message="Your prompt was blocked by our content policy.",
                ),
                **({"model": "gpt-5-2025-08-07"} if usage is not None else {}),
            ),
            sequence_number=4,
        )
    )

    result = await _generate_responses_from_events(events)
    assert isinstance(result, tuple)
    output = result[0]
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output._rejection is (before_failed == "bookkeeping")
    if usage is None:
        assert output.usage is None
        assert output.model == "gpt-5"
    else:
        assert output.usage is not None
        assert output.usage.output_tokens == 3
        assert output.model == "gpt-5-2025-08-07"


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gpt-4o", True),
        ("gpt-5", True),
        ("gpt-5.6-sol", True),
        ("gpt-6-astra", True),
        ("gpt-6-sol", True),
        ("gpt-6-luna", True),
        ("gpt-6.1-sol", True),
        ("gpt-6.1-terra", True),
        ("gpt-6.2-astra", True),
        ("gpt-6.2-sol", True),
        ("my-gpt-6-deployment", True),
        ("gpt-35-turbo", False),
        ("gpt-4", False),
    ],
)
def test_maybe_code_interpreter_tool_model_gating(model_name, expected):
    from inspect_ai.model._openai_responses import maybe_code_interpreter_tool

    tool = ToolInfo(
        name="code_execution",
        description="Execute code",
        options={"providers": {"openai": True}},
    )
    assert (maybe_code_interpreter_tool(model_name, tool) is not None) is expected


@pytest.mark.parametrize("shape", ["string", "input_text", "output_text"])
def test_responses_bridge_preserves_multiple_internal_blocks(shape: str) -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._internal import content_internal_tag

    text = (
        '<think signature="sig">reasoning</think>first'
        + content_internal_tag({"a": 1})
        + content_internal_tag({"b": 2})
        + "last"
    )
    item = cast(
        ResponseInputItemParam,
        (
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
            if shape == "output_text"
            else {
                "role": "assistant",
                "content": [{"type": "input_text", "text": text}]
                if shape == "input_text"
                else text,
            }
        ),
    )
    [message] = messages_from_responses_input([item], tools=[])
    assert isinstance(message.content, list)
    assert message.content == [
        ContentReasoning(reasoning="reasoning", signature="sig"),
        ContentText(text="first", internal={"a": 1}),
        ContentText(text="", internal={"b": 2}),
        ContentText(text="last"),
    ]


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize(
    "texts", [["first", "second"], ["first", "middle", "first"], ["first", "", "last"]]
)
def test_responses_bridge_replays_distinct_blocks_with_shared_state(
    duplicate: bool,
    serialized: bool,
    texts: list[str],
) -> None:
    from typing import Any, cast

    from openai.types.responses import ResponseInputItemParam
    from pydantic import JsonValue

    from inspect_ai.agent._bridge.responses_impl import (
        messages_from_responses_input,
        responses_output_items_from_assistant_message,
    )
    from inspect_ai.model._internal import content_internal_tag
    from inspect_ai.model._openai_responses import MESSAGE_ID

    internal: dict[str, JsonValue] = {MESSAGE_ID: "msg_shared"}
    text = "".join(text + content_internal_tag(internal) for text in texts)
    item = cast(ResponseInputItemParam, {"role": "assistant", "content": text})
    items = (
        [
            cast(ResponseInputItemParam, output.model_dump())
            for output in responses_output_items_from_assistant_message(
                ChatMessageAssistant(
                    content=[
                        ContentText(text=text, internal=internal) for text in texts
                    ]
                )
            )
        ]
        if serialized
        else [item]
    )
    [message] = messages_from_responses_input(
        items * 2 if duplicate else items, tools=[]
    )
    assert message.content == [
        ContentText(text=text, internal=internal) for text in texts
    ]
    assert isinstance(message, ChatMessageAssistant)
    [replayed_item] = _openai_input_items_from_chat_message_assistant(message)
    replayed = cast(dict[str, Any], replayed_item)
    assert replayed["type"] == "message"
    assert replayed["id"] == "msg_shared"
    assert [part["text"] for part in replayed["content"]] == texts


@pytest.mark.parametrize("text", ["first", ""])
@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("with_ids", [False, True])
def test_responses_bridge_replay_preserves_text_separated_by_reasoning(
    text: str, duplicate: bool, with_ids: bool
) -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import (
        messages_from_responses_input,
        responses_output_items_from_assistant_message,
    )

    original = ChatMessageAssistant(
        content=[
            ContentText(text=text, internal={MESSAGE_ID: "msg_shared"}),
            ContentReasoning(reasoning="middle"),
            ContentText(text=text, internal={MESSAGE_ID: "msg_shared"}),
        ]
    )
    items = [
        cast(ResponseInputItemParam, output.model_dump())
        for output in responses_output_items_from_assistant_message(original)
    ]
    assert len(items) == 3
    if not with_ids:
        items = [
            cast(
                ResponseInputItemParam,
                {key: value for key, value in item.items() if key != "id"},
            )
            for item in items
        ]
    [restored] = messages_from_responses_input(
        items * 2 if duplicate else items, tools=[]
    )
    assert restored.content == original.content


@pytest.mark.parametrize("duplicate", [False, True])
def test_responses_bridge_replay_preserves_trailing_plain_text(duplicate: bool) -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam
    from pydantic import JsonValue

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._internal import content_internal_tag

    internal: dict[str, JsonValue] = {MESSAGE_ID: "msg_shared"}
    item = cast(
        ResponseInputItemParam,
        {
            "role": "assistant",
            "content": "first" + content_internal_tag(internal) + "last",
        },
    )
    [message] = messages_from_responses_input(
        [item, item] if duplicate else [item], tools=[]
    )
    assert message.content == [
        ContentText(text="first", internal=internal),
        ContentText(text="last"),
    ]


def test_responses_api_provider_ids_logged_without_raw_calls(tmp_path) -> None:
    """Request ids for every HTTP attempt and the response id survive `log_model_api=False`."""
    import httpx2
    from openai import DefaultAsyncHttpxClient

    from inspect_ai.event._model import ModelEvent
    from inspect_ai.log import read_eval_log
    from inspect_ai.model import ModelRequestId
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    generate_attempts = 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal generate_attempts
        if HttpxHooks.REQUEST_ID_HEADER in request.headers:
            generate_attempts += 1
        if generate_attempts == 1:
            return httpx2.Response(
                429,
                headers={"x-request-id": "req_rate_limited", "retry-after-ms": "10"},
                json={"error": {"message": "rate limited", "type": "rate_limit"}},
                request=request,
            )
        return httpx2.Response(
            200,
            headers={"x-request-id": "req_ok"},
            json={
                "id": "resp_ok",
                "object": "response",
                "created_at": 0,
                "model": "test",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_ok",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": "hi", "annotations": []}
                        ],
                    }
                ],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            },
            request=request,
        )

    model = get_model(
        "openai/gpt-4o",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        responses_api=True,
        memoize=False,
    )
    log = eval(
        Task(dataset=[Sample(input="hello")], solver=[generate()]),
        model=model,
        log_model_api=False,
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success"

    log = read_eval_log(log.location)
    assert log.samples
    [event] = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
    assert event.call is None
    assert event.output.response_id == "resp_ok"
    assert event.request_ids == [
        ModelRequestId(id="req_rate_limited", header="x-request-id", status=429),
        ModelRequestId(id="req_ok", header="x-request-id", status=200),
    ]


@pytest.mark.parametrize(
    ("execution", "provider_call_id"), [("server", None), ("client", "call_search")]
)
async def test_tool_search_followup_preserves_execution(
    execution: Literal["server", "client"], provider_call_id: str | None
) -> None:
    import httpx2
    from openai import DefaultAsyncHttpxClient
    from openai.types.responses import FunctionToolParam

    from inspect_ai.agent._bridge.responses_impl import tool_from_responses_tool
    from inspect_ai.model import messages_from_openai_responses
    from inspect_ai.model._openai_responses import init_sample_openai_assistant_internal

    init_sample_openai_assistant_internal()
    item_id = "tsc_catalog"
    tool = tool_from_responses_tool(
        {"type": "tool_search", "execution": execution},
        web_search_providers={},
        code_execution_providers={},
        allow_remote_mcp=False,
    )
    assert tool is not None
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "resp_catalog",
                "object": "response",
                "created_at": 0,
                "model": "gpt-5.4",
                "status": "completed",
                "output": [
                    {
                        "type": "tool_search_call",
                        "id": item_id,
                        "call_id": provider_call_id,
                        "execution": execution,
                        "arguments": {"paths": ["catalog"]},
                        "status": "completed",
                    }
                ],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            },
            request=request,
        )

    discovered_tool = FunctionToolParam(
        type="function",
        name="read_catalog",
        parameters={"type": "object", "properties": {}},
        strict=False,
    )
    async with get_model(
        "openai/gpt-5.4",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        responses_api=True,
        memoize=False,
    ) as model:
        first = await model.generate("Find catalog tools", tools=[tool])
        assert first.message.tool_calls is not None
        [search] = first.message.tool_calls
        assert search.id == (provider_call_id or item_id)

        messages = await messages_from_openai_responses(
            [
                {
                    "type": "tool_search_call",
                    "id": "tsc_bridge",
                    "call_id": search.id,
                    "execution": "client",
                    "arguments": {"paths": ["catalog", "inventory"]},
                    "status": "completed",
                },
                {
                    "type": "tool_search_output",
                    "call_id": search.id,
                    "execution": "client",
                    "tools": [discovered_tool],
                    "status": "completed",
                },
            ]
        )
        await model.generate(messages, tools=[tool])

    call, output = requests[-1]["input"]
    assert call["type"] == "tool_search_call"
    assert call["execution"] == execution
    assert call.get("call_id") == provider_call_id
    assert "id" not in call
    assert call["arguments"] == {"paths": ["catalog", "inventory"]}
    assert output["type"] == "tool_search_output"
    assert (output["execution"], output["call_id"]) == (execution, provider_call_id)
    assert output["tools"] == [discovered_tool]


def test_tool_call_id_repeated_in_a_response_caches_no_item():
    from openai.types.responses import ResponseFunctionToolCall

    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._openai_responses import (
        _process_response_output_items,
        assistant_internal,
    )

    init_sample_assistant_internal()
    outputs = [
        ResponseFunctionToolCall(
            type="function_call",
            id=f"fc_{n}",
            call_id="call_shared",
            name="bash",
            arguments=f'{{"command": "ls {n}"}}',
        )
        for n in range(2)
    ]
    _process_response_output_items(outputs, [])

    assert "call_shared" not in assistant_internal().tool_calls


def test_an_unchanged_computer_call_replays_its_item_without_safety_checks():
    from inspect_ai.model._openai_responses import _replayed_item
    from inspect_ai.tool._tool_call import ToolCall

    # as a live response dumps it: no `pending_safety_checks` or `status`
    item: Any = {
        "type": "computer_call",
        "id": "cu_1",
        "call_id": "call_computer",
        "actions": [{"type": "screenshot"}],
    }
    call = ToolCall(
        id="call_computer",
        function="computer",
        arguments={"actions": [{"action": "screenshot"}]},
    )

    assert _replayed_item(dict(item), call) == item


@pytest.mark.parametrize(
    "lacks",
    [("pending_safety_checks",), ("pending_safety_checks", "status")],
    ids=["as the API writes it", "as it replays, without a status too"],
)
async def test_a_computer_call_without_safety_checks_is_read(
    lacks: tuple[str, ...],
) -> None:
    from inspect_ai.model import messages_from_openai_responses

    item: Any = {
        "type": "computer_call",
        "id": "cu_1",
        "call_id": "call_computer",
        "status": "completed",
        "actions": [{"type": "screenshot"}],
        "pending_safety_checks": [],
    }
    for field in lacks:
        del item[field]
    sent: Any = dict(item)

    messages = await messages_from_openai_responses(
        [{"role": "user", "content": "hi"}, sent], "gpt-5.4-mini"
    )

    assistant = messages[-1]
    assert isinstance(assistant, ChatMessageAssistant)
    [call] = assistant.tool_calls or []
    assert (call.id, call.function) == ("call_computer", "computer")
    assert call.arguments == {"actions": [{"action": "screenshot"}]}
    # the item isn't given what it lacks
    assert sent == item


@pytest.mark.parametrize(
    "raw", ['{"command":   "ls"}', '{"command": "ls"', "ls -la", "2024-01-01"]
)
def test_an_unchanged_function_call_replays_its_item(raw: str) -> None:
    from inspect_ai.model._call_tools import parse_tool_call
    from inspect_ai.model._openai_responses import _replayed_item
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    item: Any = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "bash",
        "arguments": raw,
    }

    # as the Responses parse makes the call, with its tools
    bash = ToolInfo(
        name="bash",
        description="Run a command.",
        parameters=ToolParams(properties={"command": ToolParam(type="string")}),
    )
    call = parse_tool_call("call_1", "bash", raw, [bash])

    assert _replayed_item(dict(item), call) == item


def test_a_changed_call_whose_arguments_json_cant_encode_replays_no_item() -> None:
    import datetime

    from inspect_ai.model._openai_responses import _replayed_item
    from inspect_ai.tool._tool_call import ToolCall

    item: Any = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "bash",
        "arguments": "2024-01-01",
    }
    call = ToolCall(
        id="call_1", function="bash", arguments={"day": datetime.date(2024, 1, 2)}
    )

    # the call replays from itself
    assert _replayed_item(item, call) is None


@pytest.mark.parametrize(
    "arguments",
    [
        # int() rejects the coordinate
        {"actions": [{"action": "left_click", "coordinate": ["10px", "20"]}]},
        # no `actions` list
        {"action": "left_click", "coordinate": [1, 2]},
    ],
    ids=["coordinate", "no_actions"],
)
async def test_a_computer_call_that_cant_replay_natively_replays_with_its_result_as_a_function(
    arguments: dict[str, Any],
) -> None:
    from openai.types.responses import ResponseComputerToolCall

    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._openai_responses import (
        assistant_internal,
        openai_responses_inputs,
    )
    from inspect_ai.model._providers._openai_computer_use import (
        tool_call_from_openai_computer_tool_call,
    )
    from inspect_ai.tool._tool_call import ToolCall

    init_sample_assistant_internal()
    item: Any = {
        "type": "computer_call",
        "id": "cu_1",
        "call_id": "call_c",
        "actions": [{"type": "click", "button": "left", "x": 1, "y": 2}],
        "pending_safety_checks": [],
        "status": "completed",
    }
    assistant_internal().tool_calls["call_c"] = cast(Any, dict(item))
    generated = tool_call_from_openai_computer_tool_call(
        ResponseComputerToolCall.model_validate(item)
    )
    # arguments approval or a filter gave the call, then the call proposed again
    changed = ToolCall(id="call_c", function="computer", arguments=arguments)
    result = ChatMessageTool(content="ok", tool_call_id="call_c", function="computer")

    items: list[Any] = await openai_responses_inputs(
        [
            ChatMessageAssistant(content="", tool_calls=[changed]),
            result,
            ChatMessageAssistant(content="", tool_calls=[generated]),
            result,
        ]
    )

    assert [item["type"] for item in items] == [
        "function_call",
        "function_call_output",
        "computer_call",
        "computer_call_output",
    ]
    # serializing leaves the sample's replay state as it was
    assert assistant_internal().tool_calls["call_c"] == item


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("reasoning_id", [None, "bridge_reasoning"])
def test_responses_bridge_preserves_idless_text_around_reasoning(
    duplicate: bool,
    reasoning_id: str | None,
) -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam
    from pydantic import JsonValue

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._internal import content_internal_tag

    state: dict[str, JsonValue] = {MESSAGE_ID: "msg_shared"}
    items = cast(
        list[ResponseInputItemParam],
        [
            {"role": "assistant", "content": "first" + content_internal_tag(state)},
            {
                "type": "message",
                "id": reasoning_id,
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": "<think>middle</think>",
                        "annotations": [],
                    }
                ],
            }
            if reasoning_id is not None
            else {"role": "assistant", "content": "<think>middle</think>"},
            {"role": "assistant", "content": "first" + content_internal_tag(state)},
        ],
    )
    [restored] = messages_from_responses_input(
        items * 2 if duplicate else items, tools=[]
    )
    assert restored.content == [
        ContentText(text="first", internal=state),
        ContentReasoning(reasoning="middle"),
        ContentText(text="first", internal=state),
    ]


def test_responses_bridge_preserves_idless_text_around_distinct_tool_calls() -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam
    from pydantic import JsonValue

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._internal import content_internal_tag

    state: dict[str, JsonValue] = {MESSAGE_ID: "msg_shared"}
    items = cast(
        list[ResponseInputItemParam],
        [
            {"role": "assistant", "content": "first" + content_internal_tag(state)},
            {
                "type": "function_call",
                "call_id": "call1",
                "name": "one",
                "arguments": "{}",
            },
            {"role": "assistant", "content": "first" + content_internal_tag(state)},
            {
                "type": "function_call",
                "call_id": "call2",
                "name": "two",
                "arguments": "{}",
            },
        ],
    )
    [restored] = messages_from_responses_input(items, tools=[])
    assert restored.content == [ContentText(text="first", internal=state)] * 2
    assert isinstance(restored, ChatMessageAssistant)
    assert restored.tool_calls is not None
    assert [call.id for call in restored.tool_calls] == ["call1", "call2"]


@pytest.mark.parametrize("refusal", [False, True])
def test_responses_bridge_output_part_preserves_multiple_internal_blocks(
    refusal: bool,
) -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._internal import content_internal_tag

    text = (
        "first"
        + content_internal_tag({"a": 1})
        + "second"
        + content_internal_tag({"b": 2})
    )
    item = cast(
        ResponseInputItemParam,
        {
            "type": "message",
            "id": "bridge1",
            "role": "assistant",
            "status": "completed",
            "content": [
                {"type": "refusal", "refusal": text}
                if refusal
                else {"type": "output_text", "text": text, "annotations": []}
            ],
        },
    )
    [restored] = messages_from_responses_input([item], tools=[])
    assert restored.content == [
        ContentText(text="first", internal={"a": 1}, refusal=True if refusal else None),
        ContentText(
            text="second", internal={"b": 2}, refusal=True if refusal else None
        ),
    ]


@pytest.mark.parametrize("with_ids", [False, True])
def test_responses_bridge_replays_surrogate_internal_state(with_ids: bool) -> None:
    from typing import cast

    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input
    from inspect_ai.model._internal import content_internal_tag

    values = ["msg \ud800", "msg \\ud800"]
    items = [
        cast(
            ResponseInputItemParam,
            {
                "role": "assistant",
                "content": "same" + content_internal_tag({"id": value}),
                **({"id": f"item_{index}"} if with_ids else {}),
            },
        )
        for index, value in enumerate(values)
    ]
    [message] = messages_from_responses_input(items * 2, tools=[])
    assert message.content == [
        ContentText(text="same", internal={"id": value}) for value in values
    ]


@pytest.mark.parametrize("with_type", [False, True])
def test_responses_bridge_assistant_output_text_without_type(
    with_type: bool,
) -> None:
    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input

    assistant_item: dict[str, Any] = {
        "role": "assistant",
        "content": [{"type": "output_text", "text": "The capital of France is Paris."}],
    }
    if with_type:
        assistant_item["type"] = "message"

    messages = messages_from_responses_input(
        cast(
            list[ResponseInputItemParam],
            [
                {"role": "user", "content": "What is the capital of France?"},
                assistant_item,
            ],
        ),
        tools=[],
    )
    assert len(messages) == 2
    assert isinstance(messages[1], ChatMessageAssistant)
    assert messages[1].text == "The capital of France is Paris."


def test_responses_bridge_assistant_refusal_without_type() -> None:
    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input

    messages = messages_from_responses_input(
        cast(
            list[ResponseInputItemParam],
            [
                {"role": "user", "content": "Help me with this."},
                {
                    "role": "assistant",
                    "content": [{"type": "refusal", "refusal": "I cannot help."}],
                },
            ],
        ),
        tools=[],
    )
    assert len(messages) == 2
    assert isinstance(messages[1], ChatMessageAssistant)
    assert messages[1].content == [ContentText(text="I cannot help.", refusal=True)]


def test_responses_bridge_assistant_output_text_without_type_before_tool_call() -> None:
    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.agent._bridge.responses_impl import messages_from_responses_input

    messages = messages_from_responses_input(
        cast(
            list[ResponseInputItemParam],
            [
                {"role": "user", "content": "Check the weather."},
                {
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Checking weather."}],
                },
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "get_weather",
                    "arguments": '{"city": "Paris"}',
                },
            ],
        ),
        tools=[],
    )
    assert len(messages) == 2
    assistant = messages[1]
    assert isinstance(assistant, ChatMessageAssistant)
    assert assistant.text == "Checking weather."
    assert assistant.tool_calls is not None
    assert [call.function for call in assistant.tool_calls] == ["get_weather"]


def test_responses_assistant_message_predicates_without_type() -> None:
    from openai.types.responses import ResponseInputItemParam

    from inspect_ai.model._openai_responses import (
        is_assistant_message_param,
        is_response_input_message,
        is_response_output_message,
        is_simple_assistant_message,
    )

    output_without_type = cast(
        ResponseInputItemParam,
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Paris"}],
        },
    )
    assert is_response_output_message(output_without_type)
    assert not is_simple_assistant_message(output_without_type)
    assert is_assistant_message_param(output_without_type)
    assert not is_response_input_message(output_without_type)

    simple_str = cast(ResponseInputItemParam, {"role": "assistant", "content": "Paris"})
    assert is_simple_assistant_message(simple_str)
    assert not is_response_output_message(simple_str)
    assert is_assistant_message_param(simple_str)

    simple_input_text = cast(
        ResponseInputItemParam,
        {
            "role": "assistant",
            "content": [{"type": "input_text", "text": "Paris"}],
        },
    )
    assert is_simple_assistant_message(simple_input_text)
    assert not is_response_output_message(simple_input_text)
    assert is_assistant_message_param(simple_input_text)

    non_message_type = cast(
        ResponseInputItemParam,
        {
            "type": "agent_message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Paris"}],
        },
    )
    assert not is_response_output_message(non_message_type)
