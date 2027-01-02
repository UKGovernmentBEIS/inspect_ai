import base64
import json
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import httpx2
import openai
import pytest
from click.testing import CliRunner
from openai import DefaultAsyncHttpxClient
from pydantic import BaseModel
from test_helpers.output_cache import check_output_cache_round_trip
from test_helpers.utils import (
    skip_if_no_openai,
    skip_if_no_openai_model,
    written_text,
)

from inspect_ai import Task, eval, eval_retry, score, task
from inspect_ai._util.content import (
    ContentData,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.dataset._dataset import Sample
from inspect_ai.event import ModelEvent
from inspect_ai.log import EvalLog, list_eval_logs, read_eval_log
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelUsage,
    get_model,
)
from inspect_ai.model._chat_message import ChatMessageSystem
from inspect_ai.model._internal import (
    CONTENT_INTERNAL_TAG,
    content_internal_tag,
    parse_content_with_internal,
    parse_content_with_internal_blocks,
)
from inspect_ai.model._model_config import ModelConfig
from inspect_ai.model._openai import openai_completion_params
from inspect_ai.model._openai_responses import (
    REASONING_ENCRYPTED_CONTENT,
    openai_responses_inputs,
)
from inspect_ai.scorer import match
from inspect_ai.tool import ToolFunction, computer, tool


def _openai_model_with_status_response(
    status_code: int,
    path: str,
    model_name: str = "openai/test",
    responses_api: bool = True,
    **model_args: Any,
) -> Model:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == path
        return httpx2.Response(
            status_code,
            headers={"allow": "GET"} if status_code == 405 else {},
            json={"detail": f"HTTP {status_code}"},
            request=request,
        )

    is_azure = model_name.startswith("openai/azure/")
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    return get_model(
        model_name,
        api_key="test",
        base_url="https://test.openai.azure.com" if is_azure else "http://test/v1",
        http_client=http_client,
        responses_api=responses_api,
        memoize=False,
        **model_args,
    )


@pytest.mark.parametrize("status_code", [404, 405])
async def test_openai_count_tokens_falls_back_for_unavailable_endpoint(
    status_code: int,
) -> None:
    async with _openai_model_with_status_response(
        status_code, "/v1/responses/input_tokens"
    ) as model:
        assert await model.count_tokens([ChatMessageUser(content="hello")]) == 1


@pytest.mark.parametrize(
    ("status_code", "error_type"),
    [
        (400, openai.BadRequestError),
        (403, openai.PermissionDeniedError),
        (500, openai.InternalServerError),
    ],
)
async def test_openai_count_tokens_propagates_other_endpoint_errors(
    status_code: int,
    error_type: type[openai.APIStatusError],
) -> None:
    async with _openai_model_with_status_response(
        status_code,
        "/v1/responses/input_tokens",
        config=GenerateConfig(max_retries=0),
        max_retries=0,
    ) as model:
        with pytest.raises(error_type):
            if status_code == 500:
                # Model.count_tokens() wraps retryable 5xx errors in tenacity.
                await model.api.count_tokens([ChatMessageUser(content="hello")])
            else:
                await model.count_tokens([ChatMessageUser(content="hello")])


@pytest.mark.parametrize("status_code", [404, 405])
@pytest.mark.parametrize(
    ("reasoning_part", "baseline_part", "expected_extra"),
    [
        pytest.param(
            ContentReasoning(
                reasoning="A" * 50,
                redacted=True,
                internal={REASONING_ENCRYPTED_CONTENT: "Z" * 500},
            ),
            None,
            10,
            id="redacted-ignores-internal",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="A" * 50,
                redacted=True,
                summary="secret reasoning summary that must not double count",
            ),
            None,
            10,
            id="redacted-summary-not-double-counted",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                summary="visible summary text",
                internal={REASONING_ENCRYPTED_CONTENT: "B" * 25},
            ),
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                summary="visible summary text",
            ),
            5,
            id="non-redacted-keeps-summary-and-adds-blob",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                summary="visible summary text",
            ),
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                summary="visible summary text",
            ),
            0,
            id="non-redacted-without-internal",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                internal={REASONING_ENCRYPTED_CONTENT: ""},
            ),
            None,
            0,
            id="empty-internal-blob",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                internal={REASONING_ENCRYPTED_CONTENT: None},
            ),
            None,
            0,
            id="none-internal-blob",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                internal={REASONING_ENCRYPTED_CONTENT: 123},
            ),
            None,
            0,
            id="non-string-internal-blob",
        ),
        pytest.param(
            ContentReasoning(reasoning="", redacted=True),
            None,
            0,
            id="empty-redacted-blob",
        ),
        pytest.param(
            ContentReasoning(
                reasoning="plain reasoning",
                redacted=False,
                internal={REASONING_ENCRYPTED_CONTENT: "é" * 11},
            ),
            None,
            5,
            id="utf8-multibyte-blob",
        ),
        pytest.param(
            ContentReasoning(reasoning="ENCRYPTED-1", redacted=True),
            None,
            3,
            id="non-base64-blob",
        ),
    ],
)
async def test_openai_count_tokens_fallback_reasoning_blob_forms(
    status_code: int,
    reasoning_part: ContentReasoning,
    baseline_part: ContentReasoning | None,
    expected_extra: int,
) -> None:
    original_summary = reasoning_part.summary
    user = ChatMessageUser(content="hello")
    assistant_content: list[Any] = [reasoning_part, ContentText(text="answer")]
    messages: list[ChatMessage] = [
        user,
        ChatMessageAssistant(content=assistant_content),
    ]
    baseline_content: list[Any] = (
        [baseline_part, ContentText(text="answer")]
        if baseline_part is not None
        else [ContentText(text="answer")]
    )
    baseline_messages: list[ChatMessage] = [
        user,
        ChatMessageAssistant(content=baseline_content),
    ]

    async with _openai_model_with_status_response(
        status_code, "/v1/responses/input_tokens", model_name="openai/gpt-5.5"
    ) as model:
        baseline = await model.count_tokens(baseline_messages)
        actual = await model.count_tokens(messages)

    assert actual == baseline + expected_extra
    assert reasoning_part.summary == original_summary
    if baseline_part is not None and baseline_part.summary:
        async with _openai_model_with_status_response(
            status_code, "/v1/responses/input_tokens", model_name="openai/gpt-5.5"
        ) as model:
            text_only = await model.count_tokens(
                [user, ChatMessageAssistant(content=[ContentText(text="answer")])]
            )
        assert baseline > text_only


@pytest.mark.parametrize(
    ("model_name", "path", "expected_extra"),
    [
        ("openai/gpt-5", "/v1/responses/input_tokens", 5),
        ("openai/gpt-5.5", "/v1/responses/input_tokens", 5),
        ("openai/o3", "/v1/responses/input_tokens", 5),
        (
            "openai/azure/my-custom-deployment",
            "/openai/responses/input_tokens",
            5,
        ),
        ("openai/gpt-5.6-sol", "/v1/responses/input_tokens", 15),
        ("openai/gpt-6-astra", "/v1/responses/input_tokens", 15),
        (
            "openai/azure/my-gpt-5.6-deployment",
            "/openai/responses/input_tokens",
            15,
        ),
        ("openai/codename-preview", "/v1/responses/input_tokens", 15),
    ],
)
async def test_openai_count_tokens_fallback_turn_boundary_by_model(
    model_name: str,
    path: str,
    expected_extra: int,
) -> None:
    user1 = ChatMessageUser(content="turn 1")
    user2 = ChatMessageUser(content="turn 2")
    messages: list[ChatMessage] = [
        user1,
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="X" * 50, redacted=True),
                ContentText(text="answer 1"),
            ]
        ),
        user2,
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="Y" * 25, redacted=True),
                ContentText(text="answer 2"),
            ]
        ),
    ]
    baseline_messages: list[ChatMessage] = [
        user1,
        ChatMessageAssistant(content=[ContentText(text="answer 1")]),
        user2,
        ChatMessageAssistant(content=[ContentText(text="answer 2")]),
    ]

    async with _openai_model_with_status_response(
        404, path, model_name=model_name
    ) as model:
        baseline = await model.count_tokens(baseline_messages)
        actual = await model.count_tokens(messages)

    assert actual == baseline + expected_extra


async def test_openai_count_tokens_fallback_azure_family_replays_earlier_turns() -> (
    None
):
    from inspect_ai.model import ModelInfo, set_model_info
    from inspect_ai.model._model_info import clear_model_info_cache

    user1 = ChatMessageUser(content="turn 1")
    user2 = ChatMessageUser(content="turn 2")
    messages: list[ChatMessage] = [
        user1,
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="X" * 50, redacted=True),
                ContentText(text="answer 1"),
            ]
        ),
        user2,
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="Y" * 25, redacted=True),
                ContentText(text="answer 2"),
            ]
        ),
    ]
    baseline_messages: list[ChatMessage] = [
        user1,
        ChatMessageAssistant(content=[ContentText(text="answer 1")]),
        user2,
        ChatMessageAssistant(content=[ContentText(text="answer 2")]),
    ]

    # ModelAPI.model_family() checks (self.model_name, self.canonical_name()),
    # i.e. ("azure/my-custom-deployment", "openai/my-custom-deployment"), not
    # str(model); canonical_name() also satisfies get_model_info().
    set_model_info("openai/my-custom-deployment", ModelInfo(family="gpt-5.6-sol"))
    try:
        async with _openai_model_with_status_response(
            404,
            "/openai/responses/input_tokens",
            model_name="openai/azure/my-custom-deployment",
        ) as model:
            baseline = await model.count_tokens(baseline_messages)
            actual = await model.count_tokens(messages)
    finally:
        clear_model_info_cache()

    assert actual == baseline + 15


async def test_openai_count_tokens_fallback_message_shapes() -> None:
    async with _openai_model_with_status_response(
        404, "/v1/responses/input_tokens", model_name="openai/gpt-5.5"
    ) as gpt55:
        # Multiple reasoning blocks round up once across total bytes (2 + 2 = 4 -> 1).
        user = ChatMessageUser(content="hello")
        base_multi = await gpt55.count_tokens(
            [
                user,
                ChatMessageAssistant(content=[ContentText(text="a")]),
                ChatMessageAssistant(content=[ContentText(text="b")]),
            ]
        )
        multi = await gpt55.count_tokens(
            [
                user,
                ChatMessageAssistant(
                    content=[
                        ContentReasoning(reasoning="aa", redacted=True),
                        ContentText(text="a"),
                    ]
                ),
                ChatMessageAssistant(
                    content=[
                        ContentReasoning(reasoning="bb", redacted=True),
                        ContentText(text="b"),
                    ]
                ),
            ]
        )
        assert multi == base_multi + 1

        # Interleaved tool calls within the same turn keep all reasoning blocks.
        tool_base = await gpt55.count_tokens(
            [
                user,
                ChatMessageAssistant(content=[ContentText(text="call 1")]),
                ChatMessageTool(content="res 1", tool_call_id="c1", function="f1"),
                ChatMessageAssistant(content=[ContentText(text="call 2")]),
                ChatMessageTool(content="res 2", tool_call_id="c2", function="f2"),
            ]
        )
        tool_with_blobs = await gpt55.count_tokens(
            [
                user,
                ChatMessageAssistant(
                    content=[
                        ContentReasoning(reasoning="A" * 25, redacted=True),
                        ContentText(text="call 1"),
                    ]
                ),
                ChatMessageTool(content="res 1", tool_call_id="c1", function="f1"),
                ChatMessageAssistant(
                    content=[
                        ContentReasoning(reasoning="B" * 15, redacted=True),
                        ContentText(text="call 2"),
                    ]
                ),
                ChatMessageTool(content="res 2", tool_call_id="c2", function="f2"),
            ]
        )
        assert tool_with_blobs == tool_base + 8

        # No user message keeps all reasoning blocks.
        no_user_base = await gpt55.count_tokens(
            [
                ChatMessageAssistant(content=[ContentText(text="call 1")]),
                ChatMessageTool(content="res 1", tool_call_id="c1", function="f1"),
            ]
        )
        no_user_with_blob = await gpt55.count_tokens(
            [
                ChatMessageAssistant(
                    content=[
                        ContentReasoning(reasoning="A" * 25, redacted=True),
                        ContentText(text="call 1"),
                    ]
                ),
                ChatMessageTool(content="res 1", tool_call_id="c1", function="f1"),
            ]
        )
        assert no_user_with_blob == no_user_base + 5

        # Trailing user message drops earlier reasoning on gpt-5.5.
        trailing_base = await gpt55.count_tokens(
            [
                user,
                ChatMessageAssistant(content=[ContentText(text="answer")]),
                ChatMessageUser(content="follow up"),
            ]
        )
        trailing_messages: list[ChatMessage] = [
            user,
            ChatMessageAssistant(
                content=[
                    ContentReasoning(reasoning="A" * 25, redacted=True),
                    ContentText(text="answer"),
                ]
            ),
            ChatMessageUser(content="follow up"),
        ]
        assert await gpt55.count_tokens(trailing_messages) == trailing_base

        # Earlier-turn redacted summary is neither counted nor mutated.
        earlier_summary = "earlier summary text that must not double count"
        earlier_reasoning = ContentReasoning(
            reasoning="A" * 50,
            redacted=True,
            summary=earlier_summary,
        )
        earlier_messages: list[ChatMessage] = [
            user,
            ChatMessageAssistant(
                content=[earlier_reasoning, ContentText(text="answer")]
            ),
            ChatMessageUser(content="follow up"),
        ]
        assert await gpt55.count_tokens(earlier_messages) == trailing_base
        assert earlier_reasoning.summary == earlier_summary

        # Empty, system-only, and string-content assistant add zero blob tokens.
        assert await gpt55.count_tokens([]) == 1
        assert await gpt55.count_tokens([ChatMessageSystem(content="sys")]) == 1
        assert await gpt55.count_tokens(
            [user, ChatMessageAssistant(content="hi")]
        ) == await gpt55.count_tokens(
            [user, ChatMessageAssistant(content=[ContentText(text="hi")])]
        )

    # Trailing user message keeps earlier reasoning on gpt-5.6-sol.
    async with _openai_model_with_status_response(
        404, "/v1/responses/input_tokens", model_name="openai/gpt-5.6-sol"
    ) as gpt56:
        assert await gpt56.count_tokens(trailing_messages) == trailing_base + 5

    # responses_store=True still estimates encrypted reasoning blobs on fallback.
    async with _openai_model_with_status_response(
        404,
        "/v1/responses/input_tokens",
        model_name="openai/gpt-5.5",
        responses_store=True,
    ) as stored:
        base_stored = await stored.count_tokens(
            [user, ChatMessageAssistant(content=[ContentText(text="answer")])]
        )
        with_blob = await stored.count_tokens(
            [
                user,
                ChatMessageAssistant(
                    content=[
                        ContentReasoning(reasoning="A" * 25, redacted=True),
                        ContentText(text="answer"),
                    ]
                ),
            ]
        )
        assert with_blob == base_stored + 5


async def test_openai_count_tokens_leaves_native_and_non_responses_untouched() -> None:
    messages: list[ChatMessage] = [
        ChatMessageUser(content="hello"),
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="E" * 50_000, redacted=True),
                ContentText(text="answer"),
            ]
        ),
    ]
    baseline_messages: list[ChatMessage] = [
        ChatMessageUser(content="hello"),
        ChatMessageAssistant(content=[ContentText(text="answer")]),
    ]

    async def native_handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/responses/input_tokens"
        return httpx2.Response(
            200,
            json={"object": "response.input_tokens", "input_tokens": 42},
            request=request,
        )

    http_client = DefaultAsyncHttpxClient(
        transport=httpx2.MockTransport(native_handler)
    )
    async with get_model(
        "openai/gpt-5.6-sol",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as native_model:
        assert await native_model.count_tokens(messages) == 42

    async with _openai_model_with_status_response(
        404,
        "/v1/responses/input_tokens",
        model_name="openai/gpt-4o",
        responses_api=False,
    ) as completions_model:
        baseline = await completions_model.count_tokens(baseline_messages)
        actual = await completions_model.count_tokens(messages)
        assert actual == baseline


async def test_openai_count_tokens_omits_reasoning_parameter(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    captured_bodies: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/responses/input_tokens"
        captured_bodies.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={"object": "response.input_tokens", "input_tokens": 42},
            request=request,
        )

    messages: list[ChatMessage] = [
        ChatMessageUser(content="Solve 2 + 2."),
        ChatMessageAssistant(
            content=[
                ContentReasoning(
                    reasoning="enc_reasoning_blob",
                    redacted=True,
                    signature="rs_1",
                ),
                ContentText(text="4"),
            ],
            model="gpt-5.4-mini",
            source="generate",
        ),
    ]
    model_config = GenerateConfig(
        reasoning_effort="minimal",
        reasoning_summary="auto",
        reasoning_mode="pro",
    )
    call_config = GenerateConfig(
        reasoning_effort="max",
        reasoning_summary="detailed",
        reasoning_mode="pro",
    )

    for model_name in ("openai/gpt-5.4-mini", "openai/gpt-4.1"):
        http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
        async with get_model(
            model_name,
            api_key="test",
            base_url="http://test/v1",
            config=model_config,
            http_client=http_client,
            responses_api=True,
            memoize=False,
        ) as model:
            assert await model.count_tokens(messages) == 42
            assert await model.count_tokens(messages, config=call_config) == 42

    assert len(captured_bodies) == 4
    for body in captured_bodies:
        assert "reasoning" not in body
        assert any(
            item.get("type") == "reasoning"
            and item.get("encrypted_content") == "enc_reasoning_blob"
            for item in body["input"]
        )
    assert "reasoning options ignored" not in caplog.text


@pytest.mark.parametrize("status_code", [404, 405])
async def test_openai_compact_reports_unavailable_endpoint(
    status_code: int,
) -> None:
    async with _openai_model_with_status_response(
        status_code, "/v1/responses/compact"
    ) as model:
        with pytest.raises(NotImplementedError, match="endpoint not available"):
            await model.compact([ChatMessageUser(content="hello")], [])


async def test_openai_compact_preserves_user_media() -> None:
    """Images and files in user messages survive compaction and replay as input items."""
    file_data = "data:application/pdf;base64,JVBERi0x"
    image_url = "data:image/png;base64,iVBORw0KGgo"
    # the compact endpoint echoes user messages with their original input items
    body = {
        "id": "resp_1",
        "object": "response.compaction",
        "created_at": 0,
        "output": [
            {
                "id": "msg_1",
                "type": "message",
                "role": "user",
                "status": "completed",
                "content": [
                    {"type": "input_text", "text": "see attached"},
                    {
                        "type": "input_file",
                        "detail": "auto",
                        "file_data": file_data,
                        "filename": "r.pdf",
                    },
                    {"type": "input_image", "detail": "auto", "image_url": image_url},
                ],
            },
            {"id": "cmp_1", "type": "compaction", "encrypted_content": "enc"},
        ],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 1,
            "total_tokens": 11,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses/compact"
        return httpx2.Response(200, json=body, request=request)

    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    async with get_model(
        "openai/test",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        messages: list[ChatMessage] = [
            ChatMessageUser(
                content=[
                    ContentText(text="see attached"),
                    ContentDocument(document=file_data, filename="r.pdf"),
                    ContentImage(image=image_url),
                ]
            )
        ]
        compacted, _ = await model.compact(messages, [])

    user, compaction = compacted
    assert isinstance(user, ChatMessageUser)
    assert user.content == messages[0].content
    assert isinstance(compaction.content, list)
    assert isinstance(compaction.content[0], ContentData)

    # the compacted history is replayed to the model on the next request
    items = cast(list[dict[str, Any]], await openai_responses_inputs(compacted))
    content = items[0]["content"]
    assert [part["type"] for part in content] == [
        "input_text",
        "input_file",
        "input_image",
    ]
    assert content[1]["file_data"] == file_data
    assert content[1]["filename"] == "r.pdf"
    assert content[2]["image_url"] == image_url
    assert items[1]["type"] == "compaction"
    assert items[1]["encrypted_content"] == "enc"


async def test_openai_compact_propagates_other_endpoint_errors() -> None:
    async with _openai_model_with_status_response(
        403, "/v1/responses/compact"
    ) as model:
        with pytest.raises(openai.PermissionDeniedError):
            await model.compact([ChatMessageUser(content="hello")], [])


async def test_openai_compact_records_model_event_with_call() -> None:
    """The compaction's ModelEvent records its request, response and usage."""
    body = {
        "id": "resp_1",
        "object": "response.compaction",
        "created_at": 0,
        "output": [{"id": "cmp_1", "type": "compaction", "encrypted_content": "enc"}],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 1,
            "total_tokens": 11,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=body, request=request)

    init_transcript(Transcript())
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    async with get_model(
        "openai/test",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        _, usage = await model.compact(
            [ChatMessageUser(content="hello")], [], instructions="be brief"
        )

    (event,) = [e for e in transcript().events if isinstance(e, ModelEvent)]
    assert event.origin == "compaction"
    assert event.output.usage == usage
    assert usage is not None and usage.total_tokens == 11
    assert event.call is not None
    assert event.call.request["instructions"] == "be brief"
    assert event.call.response is not None
    assert event.call.response["id"] == "resp_1"


async def test_openai_compact_unavailable_endpoint_records_failed_call() -> None:
    """A compact request the endpoint refuses logs its event with the error."""
    init_transcript(Transcript())
    async with _openai_model_with_status_response(
        404, "/v1/responses/compact"
    ) as model:
        with pytest.raises(NotImplementedError):
            await model.compact([ChatMessageUser(content="hello")], [])

    (event,) = [e for e in transcript().events if isinstance(e, ModelEvent)]
    assert event.error is not None
    assert event.call is not None and event.call.error


async def test_openai_native_compaction_is_not_a_conversation_turn() -> None:
    """A compact response that keeps a user message adds no assistant turn.

    Covers log recovery (stopping right after compaction and after the next
    turn), the analysis messages and ACP replay.
    """
    from inspect_ai.agent._acp.event_mapping import replay_transcript
    from inspect_ai.analysis._dataframe.samples.table import (
        sample_messages_from_events,
    )
    from inspect_ai.log._recover._reconstruct import MessageAccumulator
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.native import CompactionNative

    turns = 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal turns
        body: dict[str, Any]
        if request.url.path.endswith("/input_tokens"):
            body = {"object": "response.input_tokens", "input_tokens": 100}
        elif request.url.path.endswith("/compact"):
            body = {
                "id": "resp_compact",
                "object": "response.compaction",
                "created_at": 0,
                "output": [
                    {
                        "id": "kept_user",
                        "type": "message",
                        "role": "user",
                        "status": "completed",
                        "content": [
                            {"type": "input_text", "text": "Original question"}
                        ],
                    },
                    {"id": "cmp_1", "type": "compaction", "encrypted_content": "enc"},
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "total_tokens": 110,
                },
            }
        else:
            turns += 1
            body = {
                "id": f"resp_{turns}",
                "object": "response",
                "created_at": 0,
                "model": "test",
                "status": "completed",
                "output": [
                    {
                        "id": f"msg_{turns}",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": f"Real answer {turns}",
                                "annotations": [],
                            }
                        ],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            }
        return httpx2.Response(200, json=body, request=request)

    def assistant_texts(messages: list[ChatMessage]) -> list[str]:
        return [m.text for m in messages if m.role == "assistant"]

    init_transcript(Transcript())
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    async with get_model(
        "openai/test",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        messages: list[ChatMessage] = [ChatMessageUser(content="Original question")]
        first = await model.generate(messages)
        messages.append(first.message)
        handler_ = compaction(CompactionNative(threshold=1000), [], model=model)
        compacted, _ = await handler_.compact_input(messages, force=True)

        events = list(transcript().events)
        (native,) = [
            e for e in events if isinstance(e, ModelEvent) and e.origin == "compaction"
        ]
        assert native.output.empty
        assert native.output.usage is not None
        assert native.output.usage.total_tokens == 110

        # recovery stopped right after the compaction
        acc = MessageAccumulator()
        acc.process_events(events)
        recovered, recovered_output = acc.result()
        assert assistant_texts(recovered) == [first.completion]
        assert recovered_output.completion == first.completion

        # analysis messages
        analysis = sample_messages_from_events(events, None)
        assert assistant_texts(analysis) == [first.completion]

        # ACP replay sends no text for the compaction
        chunks = [
            n.update.content.text
            for n in replay_transcript(events, "session")
            if n.update.session_update == "agent_message_chunk"
            and n.update.content.text
        ]
        assert chunks == [first.completion]

        # recovery after the next turn
        second = await model.generate(compacted)
        acc = MessageAccumulator()
        acc.process_events(list(transcript().events))
        recovered, recovered_output = acc.result()
        assert "Original question" not in assistant_texts(recovered)
        assert recovered_output.completion == second.completion


def _openai_chat_completions_model(paths: list[str]) -> Model:
    """An OpenAI model off the Responses API (as for `openai/gpt-4o` by default).

    Records the path of every request; chat completions answer with a summary.
    """

    async def respond(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            body: dict[str, Any] = {
                "object": "response.input_tokens",
                "input_tokens": 100,
            }
            return httpx2.Response(200, json=body, request=request)
        assert request.url.path == "/v1/chat/completions"
        body = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Summary of work."},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35},
        }
        return httpx2.Response(200, json=body, request=request)

    return get_model(
        "openai/gpt-4o",
        api_key="test",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond)),
        responses_api=False,
        memoize=False,
    )


async def test_openai_compaction_off_the_responses_api_records_no_event() -> None:
    """Native compaction off the Responses API sends nothing, so logs no event."""
    paths: list[str] = []
    init_transcript(Transcript())
    async with _openai_chat_completions_model(paths) as model:
        with pytest.raises(NotImplementedError, match="requires the Responses API"):
            await model.compact([ChatMessageUser(content="hello")], [])

    assert paths == []
    assert [e for e in transcript().events if isinstance(e, ModelEvent)] == []


async def test_openai_native_compaction_off_the_responses_api_fails_without_an_event() -> (
    None
):
    """`CompactionNative` still raises `NotImplementedError`, and links no request."""
    from inspect_ai.event import CompactionEvent
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.native import CompactionNative

    paths: list[str] = []
    init_transcript(Transcript())
    async with _openai_chat_completions_model(paths) as model:
        handler = compaction(CompactionNative(threshold=1000), [], model=model)
        with pytest.raises(NotImplementedError, match="requires the Responses API"):
            await handler.compact_input([ChatMessageUser(content="hello")], force=True)

    assert "/v1/responses/compact" not in paths
    events = transcript().events
    assert [e for e in events if isinstance(e, ModelEvent)] == []
    (failed,) = [e for e in events if isinstance(e, CompactionEvent)]
    assert failed.metadata is not None
    assert "requires the Responses API" in failed.metadata["error"]
    assert "model_events" not in failed.metadata


async def test_openai_auto_compaction_off_the_responses_api_logs_only_the_summary() -> (
    None
):
    """`CompactionAuto` falls back to summary, which is its only logged request."""
    from inspect_ai.event import CompactionEvent
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.auto import CompactionAuto

    paths: list[str] = []
    init_transcript(Transcript())
    messages: list[ChatMessage] = [
        ChatMessageUser(content="Original question"),
        ChatMessageAssistant(content="An answer."),
        ChatMessageUser(content="A follow-up."),
    ]
    async with _openai_chat_completions_model(paths) as model:
        handler = compaction(CompactionAuto(threshold=1000), [], model=model)
        await handler.compact_input(messages, force=True)

    assert "/v1/responses/compact" not in paths
    assert paths.count("/v1/chat/completions") == 1
    events = transcript().events
    (summary,) = [e for e in events if isinstance(e, ModelEvent)]
    assert summary.origin == "compaction"
    assert summary.error is None
    (event,) = [e for e in events if isinstance(e, CompactionEvent)]
    assert event.metadata is not None
    assert "error" not in event.metadata
    assert event.metadata["model_events"] == [summary.uuid]
    assert event.metadata["strategy_applied"] == "CompactionSummary"


async def test_openai_failed_compaction_links_the_error_response() -> None:
    """The failed compaction's event links the ModelEvent holding the error body."""
    from inspect_ai.event import CompactionEvent
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.native import CompactionNative

    async def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/input_tokens"):
            body = {"object": "response.input_tokens", "input_tokens": 100}
            return httpx2.Response(200, json=body, request=request)
        assert request.url.path == "/v1/responses/compact"
        return httpx2.Response(404, json={"detail": "HTTP 404"}, request=request)

    init_transcript(Transcript())
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond))
    async with get_model(
        "openai/test",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        handler = compaction(CompactionNative(threshold=1000), [], model=model)
        with pytest.raises(NotImplementedError):
            await handler.compact_input([ChatMessageUser(content="hello")], force=True)

    events = transcript().events
    (failed,) = [e for e in events if isinstance(e, CompactionEvent)]
    assert failed.metadata is not None
    assert "endpoint not available" in failed.metadata["error"]
    (event_id,) = failed.metadata["model_events"]
    (event,) = [e for e in events if isinstance(e, ModelEvent) and e.uuid == event_id]
    assert event.call is not None and event.call.error
    assert "HTTP 404" in json.dumps(event.call.response)


@pytest.mark.parametrize(
    "output",
    [
        [],
        [
            {
                "id": "kept_user",
                "type": "message",
                "role": "user",
                "status": "completed",
                "content": [{"type": "input_text", "text": "hello"}],
            }
        ],
    ],
    ids=["no-output", "no-compaction-item"],
)
@pytest.mark.parametrize("via", ["model", "native"])
async def test_openai_compaction_without_a_compaction_item_counts_its_usage(
    monkeypatch: pytest.MonkeyPatch, output: list[dict[str, Any]], via: str
) -> None:
    """A billed compact response with no compaction item fails, counting its usage once.

    The error is a `ValueError`, as before its usage was recorded, from
    `Model.compact()` and from `CompactionNative`. The usage reaches the
    failed event, the token limit, the sample's model usage and the usage
    hook.
    """
    from inspect_ai.event import CompactionEvent
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.native import CompactionNative
    from inspect_ai.model._model import init_sample_model_usage, sample_model_usage
    from inspect_ai.util import token_limit

    compact_requests = 0

    async def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal compact_requests
        if request.url.path.endswith("/input_tokens"):
            body = {"object": "response.input_tokens", "input_tokens": 100}
            return httpx2.Response(200, json=body, request=request)
        assert request.url.path == "/v1/responses/compact"
        compact_requests += 1
        body = {
            "id": "resp_compact",
            "object": "response.compaction",
            "created_at": 0,
            "output": output,
            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
        }
        return httpx2.Response(200, json=body, request=request)

    hooked: list[ModelUsage] = []

    async def emit_model_usage(
        model_name: str,
        usage: ModelUsage,
        call_duration: float,
        retries: int,
        event_id: str | None = None,
    ) -> None:
        hooked.append(usage)

    monkeypatch.setattr("inspect_ai.hooks._hooks.emit_model_usage", emit_model_usage)
    init_transcript(Transcript())
    init_sample_model_usage()
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond))
    async with get_model(
        "openai/test",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        handler = compaction(CompactionNative(threshold=1000), [], model=model)
        with token_limit(10_000) as limit:
            with pytest.raises(ValueError, match="No ResponseCompactionItem") as raised:
                if via == "model":
                    await model.compact([ChatMessageUser(content="hello")], [])
                else:
                    await handler.compact_input(
                        [ChatMessageUser(content="hello")], force=True
                    )

    assert not isinstance(raised.value, NotImplementedError)
    assert compact_requests == 1
    events = transcript().events
    (event,) = [e for e in events if isinstance(e, ModelEvent)]
    assert event.error is not None and "No ResponseCompactionItem" in event.error
    assert event.output.empty
    assert event.output.usage is not None
    assert event.output.usage.total_tokens == 110
    assert limit.usage == 110
    assert sample_model_usage()["openai/test"].total_tokens == 110
    assert [u.total_tokens for u in hooked] == [110]
    if via == "native":
        (failed,) = [e for e in events if isinstance(e, CompactionEvent)]
        assert failed.metadata is not None
        assert failed.metadata["model_events"] == [event.uuid]


@pytest.mark.parametrize("logging", ["errors-only", "allowance-used"])
async def test_openai_compaction_without_a_compaction_item_keeps_its_call(
    logging: str,
) -> None:
    """A billed compact response with no compaction item is logged as an error call.

    Its request and response are kept with errors-only logging
    (`log_model_api=False`) and after the default allowance of logged calls
    is used up (here by successful compactions).
    """
    from inspect_ai._util.constants import DEFAULT_LOG_MODEL_API_CALLS

    succeeded = 0 if logging == "errors-only" else DEFAULT_LOG_MODEL_API_CALLS
    compact_requests = 0

    async def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal compact_requests
        assert request.url.path == "/v1/responses/compact"
        compact_requests += 1
        item = {"id": "cmp_1", "type": "compaction", "encrypted_content": "enc"}
        body = {
            "id": "resp_compact",
            "object": "response.compaction",
            "created_at": 0,
            "output": [item] if compact_requests <= succeeded else [],
            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
        }
        return httpx2.Response(200, json=body, request=request)

    init_transcript(
        Transcript(log_model_api=False if logging == "errors-only" else None)
    )
    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond))
    async with get_model(
        "openai/test",
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        for _ in range(succeeded):
            await model.compact([ChatMessageUser(content="hello")], [])
        with pytest.raises(ValueError, match="No ResponseCompactionItem"):
            await model.compact([ChatMessageUser(content="hello")], [])

    *ok, failed = [e for e in transcript().events if isinstance(e, ModelEvent)]
    assert len(ok) == succeeded
    assert all(e.error is None and e.call is not None for e in ok)
    assert failed.error is not None and "No ResponseCompactionItem" in failed.error
    assert failed.call is not None and failed.call.error
    assert failed.call.request["input"]
    response = cast(dict[str, Any], failed.call.response)
    assert response["id"] == "resp_compact"
    assert response["output"] == []
    assert response["usage"]["total_tokens"] == 110


@pytest.mark.anyio
@skip_if_no_openai
async def test_openai_api() -> None:
    model = get_model(
        "openai/gpt-4o-mini",
        config=GenerateConfig(
            frequency_penalty=0.0,
            stop_seqs=None,
            max_tokens=50,
            presence_penalty=0.0,
            logit_bias=dict([(42, 10), (43, -10)]),
            seed=None,
            temperature=0.0,
            top_p=1.0,
        ),
    )

    message = ChatMessageUser(content="This is a test string. What are you?")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


@skip_if_no_openai
async def test_openai_output_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await check_output_cache_round_trip("openai/gpt-4o-mini", monkeypatch, tmp_path)


@skip_if_no_openai
@pytest.mark.parametrize("model_name", ["openai/gpt-5.5", "openai/gpt-5.6-luna"])
async def test_openai_temperature_dropped_for_default_reasoning_models(
    model_name: str,
) -> None:
    # gpt-5.5+ reject sampling params when reasoning at the server default
    # effort; inspect must drop them rather than send a request that 400s
    model = get_model(model_name, config=GenerateConfig(temperature=0.5))
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion


def _chat_completions_params(model_name: str, **config: Any) -> dict[str, Any]:
    """The Chat Completions request params the `openai` provider builds."""
    from inspect_ai.model._providers.openai import OpenAIAPI
    from inspect_ai.model._providers.openai_completions import (
        completion_params_completions,
    )

    api = OpenAIAPI(
        model_name=model_name,
        api_key="test-key",
        base_url="https://test.openai.azure.com"
        if model_name.startswith("azure/")
        else None,
        responses_api=False,
    )
    return completion_params_completions(api, GenerateConfig(**config), tools=False)


@pytest.mark.parametrize(
    "model_name,effort,sent",
    [
        ("gpt-4.1", None, True),
        ("gpt-4.1", "low", True),
        ("gpt-5.4", None, True),
        ("gpt-5.4", "none", True),
        ("gpt-5.4", "low", False),
        ("gpt-5.5", None, False),
        ("gpt-5.5", "none", True),
        ("gpt-6.2-sol", "low", False),
        ("o3", None, False),
        ("gpt-5", None, False),
        ("gpt-6-sol", "none", True),
        ("azure/gpt-5.4", "low", False),
        ("azure/gpt-4o", None, True),
        ("bedrock/gpt-5.6-sol", None, False),
    ],
)
def test_chat_completions_sampling_params_dropped_while_reasoning(
    model_name: str, effort: str | None, sent: bool
) -> None:
    """The API rejects them while the model reasons, as on the Responses API."""
    from unittest.mock import patch

    with patch("inspect_ai.model._providers.openai_completions.warn_once") as mock_warn:
        params = _chat_completions_params(
            model_name,
            temperature=0.5,
            top_p=0.9,
            logprobs=True,
            top_logprobs=2,
            reasoning_effort=effort,
        )

    for param in ("temperature", "top_p", "logprobs", "top_logprobs"):
        assert (param in params) is sent
        warned = any(f"'{param}'" in call.args[1] for call in mock_warn.call_args_list)
        assert warned is not sent


@pytest.mark.parametrize(
    "model_name,effort,expected",
    [
        ("gpt-5.4", "minimal", "low"),
        ("gpt-6-sol", "minimal", "low"),
        ("gpt-6.3-astra", "minimal", "low"),
        ("bedrock/gpt-5.6-sol", "minimal", "low"),
        ("gpt-5.4", "none", "none"),
        ("gpt-6-astra", "none", None),
        ("gpt-5", "minimal", "minimal"),
        ("azure/gpt-5.4", "minimal", "minimal"),
    ],
)
def test_chat_completions_effort_the_model_does_not_take(
    model_name: str, effort: str, expected: str | None
) -> None:
    """The API rejects an effort the model does not take, as on the Responses API."""
    from unittest.mock import patch

    with patch("inspect_ai.model._openai_responses.warn_once") as mock_warn:
        params = _chat_completions_params(model_name, reasoning_effort=effort)

    assert params.get("reasoning_effort") == expected
    assert mock_warn.called is (expected is None)


@pytest.mark.parametrize("model_name", ["gpt-oss-120b", "bedrock/gpt-oss-120b"])
@pytest.mark.parametrize(
    "effort,expected,warns",
    [
        (None, None, False),
        ("none", None, True),
        ("minimal", "low", False),
        ("low", "low", False),
        ("medium", "medium", False),
        ("high", "high", False),
        ("xhigh", "high", False),
        ("max", "high", False),
    ],
)
def test_chat_completions_gpt_oss_reasoning_effort(
    model_name: str,
    effort: str | None,
    expected: str | None,
    warns: bool,
) -> None:
    from unittest.mock import patch

    with patch("inspect_ai.model._providers.openai_completions.warn_once") as mock_warn:
        params = _chat_completions_params(model_name, reasoning_effort=effort)

    assert params.get("reasoning_effort") == expected
    assert ("reasoning_effort" in params) is (expected is not None)
    assert mock_warn.called is warns
    if warns:
        assert "server default applies" in mock_warn.call_args.args[1]


def test_chat_completions_drops_effort_for_older_gpt_with_warning() -> None:
    from unittest.mock import patch

    with patch("inspect_ai.model._providers.openai_completions.warn_once") as mock_warn:
        params = _chat_completions_params("gpt-4.1", reasoning_effort="high")

    assert "reasoning_effort" not in params
    assert any("reasoning_effort" in call.args[1] for call in mock_warn.call_args_list)


@pytest.mark.parametrize(
    "effort,expected,warns",
    [
        (None, None, False),
        ("none", None, True),
        ("minimal", "low", False),
        ("high", "high", False),
        ("xhigh", "high", False),
        ("max", "high", False),
    ],
)
async def test_openai_gpt_oss_chat_completions_reasoning_effort(
    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None,
    expected: str | None,
    warns: bool,
) -> None:
    from unittest.mock import patch

    bodies: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/chat/completions"
        bodies.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-oss-120b",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
            request=request,
        )

    with patch("inspect_ai.model._providers.openai_completions.warn_once") as mock_warn:
        async with get_model(
            "openai/gpt-oss-120b",
            api_key="test",
            base_url="http://test/v1",
            http_client=DefaultAsyncHttpxClient(
                transport=httpx2.MockTransport(handler)
            ),
            memoize=False,
        ) as model:
            await model.generate(
                [ChatMessageUser(content="hi")],
                config=GenerateConfig(reasoning_effort=effort),
            )

    assert len(bodies) == 1
    assert bodies[0].get("reasoning_effort") == expected
    assert ("reasoning_effort" in bodies[0]) is (expected is not None)
    assert mock_warn.called is warns
    if warns:
        assert "server default applies" in mock_warn.call_args.args[1]


@pytest.mark.parametrize(
    "model_name,effort",
    [
        ("gpt-5-chat-latest", None),
        ("gpt-5.2-chat-latest", "medium"),
        ("azure/gpt-5.4", None),
        ("azure/gpt-5.5", "none"),
    ],
)
def test_chat_completions_temperature_left_out_where_not_verified(
    model_name: str, effort: str | None
) -> None:
    """`-chat` models and Azure keep the other sampling params but not `temperature`."""
    from unittest.mock import patch

    with patch("inspect_ai.model._providers.openai_completions.warn_once") as mock_warn:
        params = _chat_completions_params(
            model_name,
            temperature=0.5,
            top_p=0.9,
            logprobs=True,
            top_logprobs=2,
            reasoning_effort=effort,
        )
    assert "temperature" not in params
    assert ["'temperature'" in call.args[1] for call in mock_warn.call_args_list] == [
        True
    ]
    assert params["top_p"] == 0.9
    assert params["logprobs"] is True
    assert params["top_logprobs"] == 2


@pytest.mark.parametrize(
    "model_name,effort,sent,warns",
    [
        # OpenAI's Chat Completions API does not take `max` for any model
        ("gpt-5.4", "max", "xhigh", False),
        ("gpt-5.6-sol", "max", "xhigh", True),
        ("gpt-6.2-sol", "max", "xhigh", True),
        ("gpt-5.6-sol", "xhigh", "xhigh", False),
        # gpt-5.0 and gpt-5.1 top out at `high`
        ("gpt-5.1", "max", "high", False),
        ("gpt-5", "xhigh", "high", False),
        ("gpt-5.2", "max", "xhigh", False),
        # o3 takes `xhigh` on Chat Completions, though not on the Responses API
        ("o3", "max", "xhigh", False),
        ("o3", "xhigh", "xhigh", False),
        # an Azure deployment name need not name its model
        ("azure/gpt-5.1", "max", "xhigh", False),
        # Bedrock's takes it from GPT-5.6
        ("bedrock/gpt-5.5", "max", "xhigh", False),
        ("bedrock/gpt-5.6-sol", "max", "max", False),
    ],
)
def test_chat_completions_max_reasoning_effort(
    model_name: str, effort: str, sent: str, warns: bool
) -> None:
    from unittest.mock import patch

    with patch("inspect_ai.model._providers.openai_completions.warn_once") as mock_warn:
        params = _chat_completions_params(model_name, reasoning_effort=effort)

    assert params["reasoning_effort"] == sent
    assert mock_warn.called is warns


@skip_if_no_openai
async def test_chat_completions_reasoning_model_with_sampling_params() -> None:
    # `num_choices` selects Chat Completions, where gpt-5.5 reasons by default
    # and the API rejects `top_p` and logprobs
    model = get_model(
        "openai/gpt-5.5",
        config=GenerateConfig(num_choices=2, top_p=0.9, logprobs=True, top_logprobs=2),
    )
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert len(output.choices) == 2
    assert output.completion


@skip_if_no_openai
@pytest.mark.parametrize("responses_api", [True, False])
@skip_if_no_openai_model("gpt-5.1")
async def test_openai_max_reasoning_effort_on_model_that_tops_out_at_high(
    responses_api: bool,
) -> None:
    model = get_model(
        "openai/gpt-5.1",
        responses_api=responses_api,
        config=GenerateConfig(reasoning_effort="max"),
    )
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion


@skip_if_no_openai
def test_chat_completions_sends_temperature_when_not_reasoning() -> None:
    # gpt-5.4 does not reason unless an effort is set, and then the API
    # accepts `temperature`
    log = eval(
        Task(dataset=[Sample(input="Say hello.")]),
        model="openai/gpt-5.4",
        model_args={"responses_api": False},
        temperature=0.5,
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    call = next(e for e in log.samples[0].events if e.event == "model").call
    assert call is not None
    assert call.request["temperature"] == 0.5


@skip_if_no_openai
async def test_chat_completions_max_reasoning_effort_live() -> None:
    model = get_model(
        "openai/gpt-5.6-luna",
        responses_api=False,
        config=GenerateConfig(reasoning_effort="max"),
    )
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion


@skip_if_no_openai
def test_openai_verbosity() -> None:
    log = eval(
        Task(dataset=[Sample(input="Please tell a story about toys.")]),
        model="openai/gpt-5.1",
        verbosity="low",
    )[0]
    assert log.status == "success"


def test_openai_completion_params_extra_body_not_mutated() -> None:
    config = GenerateConfig(
        extra_body={"metadata": {"source": "test"}, "reasoning": {"effort": "low"}}
    )

    for _ in range(2):
        params = openai_completion_params("gpt-4o-mini", config, tools=False)
        assert params["extra_body"] == {"reasoning": {"effort": "low"}}
        assert config.extra_body == {
            "metadata": {"source": "test"},
            "reasoning": {"effort": "low"},
        }


@pytest.mark.parametrize("model_name", ["openai/gpt-4o", "openai-api/example/gpt-4o"])
async def test_responses_api_sends_config_extra_body(model_name: str) -> None:
    requests: list[dict[str, Any]] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        requests.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "resp_1",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": body["model"],
                "output": [
                    {
                        "type": "message",
                        "id": "msg_1",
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

    http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    async with get_model(
        model_name,
        api_key="test",
        base_url="http://test/v1",
        http_client=http_client,
        responses_api=True,
        memoize=False,
    ) as model:
        await model.generate(
            "hi",
            config=GenerateConfig(
                extra_body={"custom_field": {"a": 1}, "input": "overridden"}
            ),
        )

    assert len(requests) == 1
    assert requests[0]["custom_field"] == {"a": 1}
    # fields Inspect builds itself are not replaced by extra_body
    assert requests[0]["input"] != "overridden"


@skip_if_no_openai
async def test_openai_reasoning_developer_messages() -> None:
    async def check_developer_messages(model_name: str):
        model = get_model(
            model_name,
            config=GenerateConfig(reasoning_effort="medium", parallel_tool_calls=True),
        )
        await model.generate(
            [
                ChatMessageSystem(content="I am a helpful assistant."),
                ChatMessageUser(content="What are you?"),
            ]
        )

    await check_developer_messages("openai/gpt-6-luna")


@skip_if_no_openai
async def test_openai_reasoning_effort() -> None:
    async def check_reasoning_effort(model_name: str, effort: str = "medium"):
        model = get_model(
            model_name,
            config=GenerateConfig(reasoning_effort=effort, parallel_tool_calls=True),  # type: ignore
        )
        message = ChatMessageUser(content="This is a test string. What are you?")
        response = await model.generate(input=[message])
        assert len(response.completion) >= 1

    await check_reasoning_effort("openai/gpt-6-luna")
    # gpt-6-luna has no "minimal" effort; "none" is its lowest
    await check_reasoning_effort("openai/gpt-6-luna", "none")


@skip_if_no_openai
async def test_openai_reasoning_max_tokens() -> None:
    async def check_max_tokens(model_name: str):
        model = get_model(
            model_name,
            config=GenerateConfig(max_tokens=4096, reasoning_effort="low"),
        )
        message = ChatMessageUser(content="This is a test string. What are you?")
        response = await model.generate(input=[message])
        assert len(response.completion) >= 1

    await check_max_tokens("openai/gpt-6-luna")


@skip_if_no_openai
def test_openai_flex_requests():
    log = eval(
        Task(),
        model="openai/gpt-6-luna",
        model_args=dict(service_tier="flex", client_timeout=1200),
    )[0]
    assert log.status == "success"


@skip_if_no_openai
def test_openai_flex_requests_not_available():
    log = eval(
        Task(),
        model="openai/gpt-4o",
        model_args=dict(service_tier="flex", client_timeout=1200),
    )[0]
    assert log.status == "error"
    assert "Invalid service_tier argument" in str(log.error)


def encode_internal(obj):
    return base64.b64encode(json.dumps(obj).encode("utf-8")).decode("utf-8")


# Valid cases
@pytest.mark.parametrize(
    "s,exp_content,exp_internal",
    [
        # Tag at start
        (
            f"<internal>{encode_internal({'foo': 1})}</internal>rest of content.",
            "rest of content.",
            {"foo": 1},
        ),
        # Tag in middle
        (
            f"before <internal>{encode_internal([1, 2, 3])}</internal> after",
            "before  after",
            [1, 2, 3],
        ),
        # Tag at end
        (
            f"content <internal>{encode_internal('bar')}</internal>",
            "content",
            "bar",
        ),
        # No tag
        ("no internal tag here", "no internal tag here", None),
        # Malformed tag (no close)
        ("<internal>notclosed", "<internal>notclosed", None),
    ],
)
def test_parse_content_with_internal_valid(s, exp_content, exp_internal):
    content, internal = parse_content_with_internal(s, "internal")
    assert content == exp_content
    assert internal == exp_internal


def test_parse_content_with_internal_blocks_preserves_every_payload() -> None:
    content = "\n".join(
        [
            "first",
            content_internal_tag({"a": 1}),
            "second",
            content_internal_tag({"b": 2}),
            "trailing text",
        ]
    )

    blocks = parse_content_with_internal_blocks(content, CONTENT_INTERNAL_TAG)

    assert [(block.text, block.internal) for block in blocks] == [
        ("first", {"a": 1}),
        ("second", {"b": 2}),
        ("trailing text", None),
    ]
    with pytest.raises(ValueError, match="multiple.*content-internal"):
        parse_content_with_internal(content, CONTENT_INTERNAL_TAG)


def test_parse_content_with_internal_blocks_preserves_plain_trailing_block() -> None:
    content = "\n".join(
        [
            "first",
            content_internal_tag({"a": 1}),
            "second",
        ]
    )

    blocks = parse_content_with_internal_blocks(content, CONTENT_INTERNAL_TAG)

    assert [(block.text, block.internal) for block in blocks] == [
        ("first", {"a": 1}),
        ("second", None),
    ]
    assert parse_content_with_internal(content, CONTENT_INTERNAL_TAG) == (
        "first\n\nsecond",
        {"a": 1},
    )


def test_parse_content_with_internal_blocks_preserves_payload_without_text() -> None:
    blocks = parse_content_with_internal_blocks(
        content_internal_tag({"a": 1}), CONTENT_INTERNAL_TAG
    )

    assert blocks == [("", {"a": 1})]


@pytest.mark.parametrize(
    "content",
    ["", "\n", "\n\n", "text", "\ntext\n", "\n\ntext\n\n", "  indented\n  text  "],
)
def test_parse_content_with_internal_blocks_without_marker_is_unchanged(
    content: str,
) -> None:
    assert parse_content_with_internal_blocks(content, CONTENT_INTERNAL_TAG) == [
        (content, None)
    ]


def test_parse_content_with_internal_blocks_keeps_invalid_later_payload() -> None:
    invalid_json = base64.b64encode(b"invalid json").decode("utf-8")
    content = "\n".join(
        [
            "first",
            content_internal_tag({"valid": True}),
            "second",
            f"<{CONTENT_INTERNAL_TAG}>{invalid_json}</{CONTENT_INTERNAL_TAG}>",
        ]
    )

    assert parse_content_with_internal_blocks(content, CONTENT_INTERNAL_TAG) == [
        ("first", {"valid": True}),
        (
            f"second\n<{CONTENT_INTERNAL_TAG}>{invalid_json}</{CONTENT_INTERNAL_TAG}>",
            None,
        ),
    ]


invalid_utf8_bytes = b"\xff\xfe\xfd"
invalid_utf8_b64 = base64.b64encode(invalid_utf8_bytes).decode("utf-8")


@pytest.mark.parametrize(
    "s",
    [
        # Valid base64 that decodes to invalid UTF-8 (e.g., bytes that are not valid UTF-8)
        "<internal>" + invalid_utf8_b64 + "</internal>content",
        # Invalid JSON after base64 decoding
        f"<internal>{base64.b64encode(b'invalid json').decode('utf-8')}</internal>content",
        # Not base64 (a quoted example of the marker)
        "The marker is <internal>example</internal>.",
    ],
)
def test_parse_content_with_internal_undecodable_is_literal(s):
    assert parse_content_with_internal(s, "internal") == (s, None)
    assert parse_content_with_internal_blocks(s, "internal") == [(s, None)]


def test_parse_content_with_internal_deeply_nested_body_is_literal():
    s = f"<internal>{base64.b64encode(b'[' * 200_000).decode('utf-8')}</internal>"
    assert parse_content_with_internal(s, "internal") == (s, None)
    assert parse_content_with_internal_blocks(s, "internal") == [(s, None)]


@pytest.mark.parametrize("depth", [101, 250, 300])
def test_parse_content_with_internal_body_that_cannot_be_content_is_literal(depth):
    """A body that decodes but nests deeper than `internal` may stays text."""
    deep = base64.b64encode(("[" * depth + "]" * depth).encode()).decode("utf-8")
    s = f"see <internal>{deep}</internal>\n<internal>{encode_internal({'a': 1})}</internal>"
    assert parse_content_with_internal(s, "internal") == (
        f"see <internal>{deep}</internal>",
        {"a": 1},
    )


@pytest.mark.parametrize(
    "literal",
    [
        "<internal>example</internal>",
        "Use the <internal> marker.",
        f"<internal>{base64.b64encode(b'[' * 200_000).decode()}</internal>",
        f"<internal>{base64.b64encode(('[' * 101 + ']' * 101).encode()).decode()}</internal>",
    ],
    ids=["quoted", "opening-only", "malformed-deep", "too-deep"],
)
def test_parse_content_with_internal_blocks_keeps_literal_between_payloads(
    literal: str,
) -> None:
    content = (
        f"first<internal>{encode_internal({'a': 1})}</internal>"
        f"{literal}\nsecond<internal>{encode_internal({'b': 2})}</internal>"
    )
    assert parse_content_with_internal_blocks(content, "internal") == [
        ("first", {"a": 1}),
        (f"{literal}\nsecond", {"b": 2}),
    ]


def test_parse_content_with_internal_body_at_the_depth_limit_is_internal():
    value = json.loads("[" * 100 + "]" * 100)
    assert parse_content_with_internal(
        f"text <internal>{encode_internal(value)}</internal>", "internal"
    ) == ("text", value)


def test_parse_content_with_internal_quoted_opening_marker_keeps_encoded():
    s = f"Use the <internal> marker.\n<internal>{encode_internal({'a': 1})}</internal>"
    assert parse_content_with_internal(s, "internal") == (
        "Use the <internal> marker.",
        {"a": 1},
    )


def test_parse_content_with_internal_body_wrapped_across_lines():
    encoded = encode_internal({"a": 1})
    s = f"text\n<internal>{encoded[:4]}\n{encoded[4:]}</internal>"
    assert parse_content_with_internal(s, "internal") == ("text", {"a": 1})


def test_parse_content_with_internal_keeps_literal_beside_encoded():
    s = f"see <internal>example</internal>\n<internal>{encode_internal({'a': 1})}</internal>\n"
    assert parse_content_with_internal(s, "internal") == (
        "see <internal>example</internal>",
        {"a": 1},
    )


async def test_chat_completions_forwards_config_extra_headers():
    """config.extra_headers must reach the chat completions request (#same as responses/compatible)."""
    from unittest.mock import AsyncMock, MagicMock

    from openai._types import NOT_GIVEN
    from openai.types.chat import ChatCompletion, ChatCompletionMessage
    from openai.types.chat.chat_completion import Choice

    from inspect_ai.model._providers.openai_completions import generate_completions
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    mock_completion = ChatCompletion.model_construct(
        id="chatcmpl-test",
        created=0,
        model="gpt-4o",
        object="chat.completion",
        choices=[
            Choice.model_construct(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage.model_construct(
                    role="assistant", content="hello"
                ),
            )
        ],
    )

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=mock_completion)

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    openai_api = MagicMock()
    openai_api.api_model_name.return_value = "gpt-4o"
    openai_api.service_tier = None
    openai_api.is_o_series.return_value = False
    openai_api.is_gpt.return_value = True
    openai_api.is_gpt_5.return_value = False

    await generate_completions(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-4o",
        input=[ChatMessageUser(content="hi")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(extra_headers={"x-custom-header": "custom-value"}),
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        openai_api=openai_api,
        batcher=None,
    )

    extra_headers = client.chat.completions.create.call_args.kwargs["extra_headers"]
    assert extra_headers["x-custom-header"] == "custom-value"
    assert extra_headers[HttpxHooks.REQUEST_ID_HEADER] == "req_1"


def test_openai_resolve_streaming_declines_azure_chat_completions() -> None:
    """Auto mode declines to stream Azure chat completions.

    Azure annotates every streamed choice chunk with `content_filter_results`,
    but the SDK stream accumulator keeps choice-level extras only from the
    first chunk, so an accumulated completion would report stale (or lose)
    content-filter stop details. A display-only on_stream request must not
    degrade results (explicit streaming=true keeps its lossy behavior, and
    the responses path is unaffected).
    """
    from typing import Any

    from inspect_ai.model._providers.openai import OpenAIAPI
    from inspect_ai.model._stream import ModelStreamObserver, model_stream_observer

    async def collect(event: Any) -> None:
        pass

    def api(model_name: str = "azure/gpt-4o", **model_args: Any) -> OpenAIAPI:
        return OpenAIAPI(
            model_name=model_name,
            base_url="https://test.openai.azure.com",
            api_key="test-key",
            **model_args,
        )

    with model_stream_observer(ModelStreamObserver("openai/test", collect)):
        assert api()._resolve_streaming(use_responses=False) is False
        assert api()._resolve_streaming(use_responses=True) is True
        assert api("openai/gpt-4o")._resolve_streaming(use_responses=False) is True
        # explicit opt-in/opt-out still wins
        assert api(streaming=True)._resolve_streaming(use_responses=False) is True
        assert (
            api("openai/gpt-4o", streaming=False)._resolve_streaming(
                use_responses=False
            )
            is False
        )
    # without an on_stream callback, auto never streams
    assert api("openai/gpt-4o")._resolve_streaming(use_responses=False) is False


async def test_azure_usage_priced_by_served_model() -> None:
    """An Azure deployment is priced by the model the response says served it."""
    from inspect_ai.model import ModelCost, set_model_cost
    from inspect_ai.model._model_info import clear_model_info_cache

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o-mini-2024-07-18",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 4,
                    "total_tokens": 7,
                },
            },
            request=request,
        )

    def cost(rate: float) -> ModelCost:
        return ModelCost(
            input=rate, output=rate, input_cache_write=rate, input_cache_read=rate
        )

    # the deployment is named for one model but serves another
    set_model_cost("openai/azure/gpt-4o", cost(1000.0))
    set_model_cost("openai/gpt-4o-mini-2024-07-18", cost(100.0))
    try:
        http_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
        async with get_model(
            "openai/azure/gpt-4o",
            api_key="test",
            base_url="https://test.openai.azure.com",
            http_client=http_client,
            responses_api=False,
            memoize=False,
        ) as model:
            output = await model.generate("hello")
        assert output.model == "gpt-4o-mini-2024-07-18"
        assert output.usage is not None
        # 7 tokens at the served model's $100/M, not the deployment's $1000/M
        assert output.usage.total_cost == pytest.approx(0.0007)
    finally:
        clear_model_info_cache()


def test_served_model_usage_azure_only() -> None:
    from inspect_ai.model import ModelOutput, ModelUsage, ServedModelUsage
    from inspect_ai.model._providers.openai import OpenAIAPI

    usage = ModelUsage(input_tokens=3, output_tokens=4, total_tokens=7)

    def served(model_name: str, output_model: str) -> object:
        api = OpenAIAPI(
            model_name=model_name,
            base_url="https://test.openai.azure.com",
            api_key="test-key",
        )
        return api.served_model_usage(ModelOutput(model=output_model, usage=usage))

    assert served("azure/my-deployment", "gpt-4o-mini-2024-07-18") == [
        ServedModelUsage("openai/gpt-4o-mini-2024-07-18", usage)
    ]
    assert served("azure/gpt-4o", "gpt-4o") is None
    assert served("gpt-4o", "gpt-4o-2024-08-06") is None


def test_openai_streaming_model_arg_normalized() -> None:
    """-M streaming=auto arrives as the YAML string "auto" and maps to auto."""
    from typing import Any

    from inspect_ai.model._providers.openai import OpenAIAPI

    def api(**model_args: Any) -> OpenAIAPI:
        return OpenAIAPI(model_name="openai/gpt-4o", api_key="test-key", **model_args)

    assert api().streaming is None
    assert api(streaming="auto").streaming is None
    assert api(streaming=True).streaming is True
    assert api(streaming=False).streaming is False
    # a typo'd value raises rather than silently forcing streaming on or off
    with pytest.raises(ValueError, match="streaming"):
        api(streaming="always")


async def test_openai_auto_stream_falls_back_when_server_rejects_streaming():
    """An on_stream-enabled stream the server rejects retries non-streamed.

    OpenAI rejects streaming per se with a 400 naming param="stream" (e.g.
    reasoning models on organizations that haven't completed verification);
    a display-only on_stream request must not fail a generate that succeeds
    without streaming (an explicit streaming=true opt-in still fails loudly).
    """
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock

    import httpx
    from openai import BadRequestError
    from openai.types.chat import ChatCompletion, ChatCompletionMessage
    from openai.types.chat.chat_completion import Choice

    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.model._providers.openai import OpenAIAPI
    from inspect_ai.model._stream import ModelStreamObserver, model_stream_observer

    mock_completion = ChatCompletion.model_construct(
        id="chatcmpl-test",
        created=0,
        model="gpt-4o",
        object="chat.completion",
        choices=[
            Choice.model_construct(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage.model_construct(
                    role="assistant", content="hello"
                ),
            )
        ],
    )

    message = "Your organization must be verified to stream this model."
    stream_rejected = BadRequestError(
        message,
        response=httpx.Response(
            400, request=httpx.Request("POST", "https://test/v1/chat/completions")
        ),
        body={
            "message": message,
            "type": "invalid_request_error",
            "param": "stream",
            "code": "unsupported_value",
        },
    )

    api = OpenAIAPI(model_name="gpt-4o", api_key="test-key")
    api.client = MagicMock()
    api.client.chat.completions.create = AsyncMock(
        side_effect=[stream_rejected, mock_completion]
    )

    async def collect(event: Any) -> None:
        pass

    with model_stream_observer(ModelStreamObserver("openai/test", collect)):
        result = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )

    assert isinstance(result, tuple)
    output, _ = result
    assert isinstance(output, ModelOutput)
    assert output.completion == "hello"

    # the first request streamed, the retry did not
    calls = api.client.chat.completions.create.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["stream"] is True
    assert "stream" not in calls[1].kwargs


async def test_chat_completions_streaming_with_non_strict_tools():
    """Streaming a tool-using request must not require strict tools.

    The SDK's resource-level `.stream()` helper raises ValueError at
    request-build time for any function tool without `strict: true`
    (inspect never sets `strict` on this path), so streaming goes through
    a raw `create(stream=True)` call instead — a display-only on_stream
    callback must not fail tool-using generates.
    """
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock

    from openai._types import NOT_GIVEN
    from openai.types.chat import ChatCompletionChunk

    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.model._providers.openai_completions import generate_completions
    from inspect_ai.model._providers.util.hooks import HttpxHooks
    from inspect_ai.tool import ToolInfo

    def chunk(payload: dict[str, Any]) -> ChatCompletionChunk:
        return ChatCompletionChunk.model_validate(
            dict(id="c1", object="chat.completion.chunk", created=0, model="gpt-4o")
            | payload
        )

    chunks = [
        chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(
                            role="assistant",
                            tool_calls=[
                                dict(
                                    index=0,
                                    type="function",
                                    id="call_1",
                                    function=dict(name="get_weather", arguments=""),
                                )
                            ],
                        ),
                        finish_reason=None,
                    )
                ]
            )
        ),
        chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(
                            tool_calls=[
                                dict(index=0, function=dict(arguments='{"city": "x"}'))
                            ]
                        ),
                        finish_reason="tool_calls",
                    )
                ]
            )
        ),
    ]

    class _FakeChunkStream:
        async def __aenter__(self) -> "_FakeChunkStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for c in chunks:
                    yield c

            return gen()

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=_FakeChunkStream())

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    openai_api = MagicMock()
    openai_api.api_model_name.return_value = "gpt-4o"
    openai_api.service_tier = None
    openai_api.is_o_series.return_value = False
    openai_api.is_gpt.return_value = True
    openai_api.is_gpt_5.return_value = False

    tool = ToolInfo(name="get_weather", description="Get the weather for a city.")

    result = await generate_completions(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-4o",
        input=[ChatMessageUser(content="hi")],
        tools=[tool],
        tool_choice="auto",
        config=GenerateConfig(),
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        openai_api=openai_api,
        batcher=None,
        streaming=True,
    )

    assert isinstance(result, tuple)
    output, _ = result
    assert isinstance(output, ModelOutput)
    assert output.choices[0].stop_reason == "tool_calls"
    tool_calls = output.choices[0].message.tool_calls
    assert tool_calls is not None
    assert tool_calls[0].function == "get_weather"
    assert tool_calls[0].arguments == {"city": "x"}

    # the wire request streamed with non-strict tools
    request = client.chat.completions.create.call_args.kwargs
    assert request["stream"] is True
    assert request["stream_options"] == {"include_usage": True}
    assert "strict" not in request["tools"][0]["function"]


async def test_chat_completions_streaming_converts_mid_stream_safeguard_block() -> None:
    """A safeguard block raised mid-stream (as a plain APIError) becomes content_filter output."""
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock

    import httpx2
    from openai import APIError
    from openai._types import NOT_GIVEN

    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.model._providers.openai_completions import generate_completions
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    error = APIError(
        message="Your prompt was blocked by our content policy.",
        request=httpx2.Request("POST", "https://test/v1/chat/completions"),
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
                raise error
                yield  # pragma: no cover

            return gen()

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=_FakeStream())

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    openai_api = MagicMock()
    openai_api.api_model_name.return_value = "gpt-4o"
    openai_api.service_model_name.return_value = "gpt-4o"
    openai_api.service_tier = None
    openai_api.is_o_series.return_value = False
    openai_api.is_gpt.return_value = True
    openai_api.is_gpt_5.return_value = False

    result = await generate_completions(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-4o",
        input=[ChatMessageUser(content="hi")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        openai_api=openai_api,
        batcher=None,
        streaming=True,
    )

    assert isinstance(result, tuple)
    output, model_call = result
    assert isinstance(output, ModelOutput)
    assert output.choices[0].stop_reason == "content_filter"
    assert "blocked" in output.completion
    assert model_call.error is True


@pytest.mark.parametrize(
    "before_error,batched,rejection,output_tokens",
    [
        pytest.param(None, False, True, None, id="status-400"),
        pytest.param(None, True, True, None, id="batched-status-400"),
        pytest.param([], False, True, None, id="stream-error-first"),
        pytest.param(
            [
                dict(choices=[dict(index=0, delta=dict(content="par"))]),
                dict(
                    choices=[],
                    usage=dict(prompt_tokens=10, completion_tokens=3, total_tokens=13),
                ),
            ],
            False,
            False,
            3,
            id="stream-error-after-usage",
        ),
    ],
)
async def test_chat_completions_converted_error_rejection_and_usage(
    before_error: list[dict[str, Any]] | None,
    batched: bool,
    rejection: bool,
    output_tokens: int | None,
) -> None:
    """A converted error is a rejection only before any output or usage, and carries the stream's usage."""
    from unittest.mock import AsyncMock, MagicMock

    from openai import APIError, BadRequestError
    from openai._types import NOT_GIVEN
    from openai.types.chat import ChatCompletionChunk

    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.model._providers.openai_completions import generate_completions
    from inspect_ai.model._providers.util.hooks import HttpxHooks

    body = dict(
        message="Your prompt was blocked by our content policy.",
        type="invalid_request_error",
        code="content_policy_violation",
    )
    request = httpx2.Request("POST", "https://test/v1/chat/completions")
    status_error = BadRequestError(
        message="blocked",
        response=httpx2.Response(status_code=400, request=request),
        body=body,
    )
    # the served model differs from the requested one (e.g. an Azure deployment)
    chunks = [
        ChatCompletionChunk.model_validate(
            dict(
                id="c",
                object="chat.completion.chunk",
                created=0,
                model="gpt-4o-2024-08-06",
            )
            | chunk
        )
        for chunk in before_error or []
    ]

    class _FakeStream:
        async def __aenter__(self) -> "_FakeStream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for chunk in chunks:
                    yield chunk
                raise APIError(message="blocked", request=request, body=body)

            return gen()

    client = MagicMock()
    if before_error is None:
        client.chat.completions.create = AsyncMock(side_effect=status_error)
    else:
        client.chat.completions.create = AsyncMock(return_value=_FakeStream())
    batcher = MagicMock()
    batcher.generate_for_request = AsyncMock(side_effect=status_error)

    http_hooks = MagicMock(spec=HttpxHooks)
    http_hooks.request = MagicMock(return_value=nullcontext("req_1"))
    http_hooks.end_request = MagicMock(return_value=None)

    openai_api = MagicMock()
    openai_api.api_model_name.return_value = "gpt-4o"
    openai_api.service_model_name.return_value = "gpt-4o"
    openai_api.service_tier = None
    openai_api.is_o_series.return_value = False
    openai_api.is_gpt.return_value = True
    openai_api.is_gpt_5.return_value = False

    result = await generate_completions(
        client=client,
        http_hooks=http_hooks,
        model_name="gpt-4o",
        input=[ChatMessageUser(content="hi")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        openai_api=openai_api,
        batcher=batcher if batched else None,
        streaming=before_error is not None,
    )

    assert isinstance(result, tuple)
    output = result[0]
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output._rejection is rejection
    if output_tokens is None:
        assert output.usage is None
        assert output.model == "gpt-4o"
    else:
        assert output.usage is not None
        assert output.usage.output_tokens == output_tokens
        # recovered usage names the model that served it
        assert output.model == "gpt-4o-2024-08-06"


# -- GPT-6 Astra (live) --
#
# Astra always reasons and rejects sampling params, so these exercise the
# frontier request shape end to end. gpt-6-astra is gated per-account, so they
# skip (rather than fail with 404 model_not_found) when the key lacks access.


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-astra")
async def test_openai_gpt_6_astra_generate() -> None:
    # temperature is dropped (with a warning) rather than sent, so this must not 400
    model = get_model(
        "openai/gpt-6-astra",
        config=GenerateConfig(temperature=0.5, reasoning_effort="low"),
    )
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion
    assert output.usage is not None


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-astra")
async def test_openai_gpt_6_astra_max_reasoning_effort() -> None:
    model = get_model(
        "openai/gpt-6-astra", config=GenerateConfig(reasoning_effort="max")
    )
    output = await model.generate([ChatMessageUser(content="What is 2 + 2?")])
    assert "4" in output.completion


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-astra")
async def test_openai_gpt_6_astra_tool_call() -> None:
    @tool
    def addition():
        async def execute(x: int, y: int):
            """Add two numbers.

            Args:
                x: First number.
                y: Second number.
            """
            return x + y

        return execute

    model = get_model("openai/gpt-6-astra")
    output = await model.generate(
        [ChatMessageUser(content="Use the addition tool to add 3 and 4.")],
        tools=[addition()],
    )
    assert output.message.tool_calls
    assert output.message.tool_calls[0].function == "addition"


# -- GPT-6 Sol / Luna (live) --
#
# Unlike Astra, Sol and Luna accept `reasoning_effort="none"`, in which case
# sampling params are sent through. Both are gated per-account like Astra.


async def _gpt_6_generate(model_name: str) -> None:
    # no effort set: the model reasons at its default (medium) and temperature
    # is dropped with a warning rather than sent, so this must not 400
    model = get_model(f"openai/{model_name}", config=GenerateConfig(temperature=0.5))
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion
    assert output.usage is not None


async def _gpt_6_none_effort_with_temperature(model_name: str) -> None:
    # `none` is sent as-is and temperature is sent alongside it
    model = get_model(
        f"openai/{model_name}",
        config=GenerateConfig(reasoning_effort="none", temperature=0.5),
    )
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion
    assert output.usage is not None
    assert (output.usage.reasoning_tokens or 0) == 0


async def _gpt_6_low_effort_with_temperature(model_name: str) -> None:
    # for models that always reason, temperature is dropped (with a warning)
    # even with an explicit effort
    model = get_model(
        f"openai/{model_name}",
        config=GenerateConfig(temperature=0.5, reasoning_effort="low"),
    )
    output = await model.generate([ChatMessageUser(content="Say hello.")])
    assert output.completion


async def _gpt_6_max_effort(model_name: str) -> None:
    model = get_model(
        f"openai/{model_name}", config=GenerateConfig(reasoning_effort="max")
    )
    output = await model.generate([ChatMessageUser(content="What is 2 + 2?")])
    assert "4" in output.completion


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-sol")
async def test_openai_gpt_6_sol_generate() -> None:
    await _gpt_6_generate("gpt-6-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-sol")
async def test_openai_gpt_6_sol_none_effort_with_temperature() -> None:
    await _gpt_6_none_effort_with_temperature("gpt-6-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-sol")
async def test_openai_gpt_6_sol_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-luna")
async def test_openai_gpt_6_luna_generate() -> None:
    await _gpt_6_generate("gpt-6-luna")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-luna")
async def test_openai_gpt_6_luna_none_effort_with_temperature() -> None:
    await _gpt_6_none_effort_with_temperature("gpt-6-luna")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6-luna")
async def test_openai_gpt_6_luna_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6-luna")


# -- GPT-6.1 Sol (live) --
#
# Like Astra (and unlike GPT-6 Sol), GPT-6.1 Sol always reasons: `none` is
# rejected and sampling params are dropped regardless of effort.


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.1-sol")
async def test_openai_gpt_6_1_sol_generate() -> None:
    await _gpt_6_generate("gpt-6.1-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.1-sol")
async def test_openai_gpt_6_1_sol_low_effort_with_temperature() -> None:
    await _gpt_6_low_effort_with_temperature("gpt-6.1-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.1-sol")
async def test_openai_gpt_6_1_sol_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6.1-sol")


# -- GPT-6.1 Terra (live) --
#
# Unlike GPT-6.1 Sol, Terra accepts `none` like GPT-6 Sol and Luna.


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.1-terra")
async def test_openai_gpt_6_1_terra_generate() -> None:
    await _gpt_6_generate("gpt-6.1-terra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.1-terra")
async def test_openai_gpt_6_1_terra_none_effort_with_temperature() -> None:
    await _gpt_6_none_effort_with_temperature("gpt-6.1-terra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.1-terra")
async def test_openai_gpt_6_1_terra_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6.1-terra")


# -- GPT-6.2 Astra / Sol (live) --
#
# Both always reason like GPT-6 Astra and GPT-6.1 Sol: `none` is rejected and
# sampling params are dropped regardless of effort.


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-astra")
async def test_openai_gpt_6_2_astra_generate() -> None:
    await _gpt_6_generate("gpt-6.2-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-astra")
async def test_openai_gpt_6_2_astra_low_effort_with_temperature() -> None:
    await _gpt_6_low_effort_with_temperature("gpt-6.2-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-astra")
async def test_openai_gpt_6_2_astra_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6.2-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-sol")
async def test_openai_gpt_6_2_sol_generate() -> None:
    await _gpt_6_generate("gpt-6.2-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-sol")
async def test_openai_gpt_6_2_sol_low_effort_with_temperature() -> None:
    await _gpt_6_low_effort_with_temperature("gpt-6.2-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-sol")
async def test_openai_gpt_6_2_sol_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6.2-sol")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-astra")
async def test_openai_gpt_6_2_astra_reasoning_removed_warns() -> None:
    await _gpt_6_2_reasoning_removed_warns("gpt-6.2-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.2-sol")
async def test_openai_gpt_6_2_sol_reasoning_removed_warns() -> None:
    await _gpt_6_2_reasoning_removed_warns("gpt-6.2-sol")


# -- GPT-6.3 Astra (live) --
#
# Always reasons like GPT-6.2 Astra, and drops replayed reasoning the same way.


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.3-astra")
async def test_openai_gpt_6_3_astra_generate() -> None:
    await _gpt_6_generate("gpt-6.3-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.3-astra")
async def test_openai_gpt_6_3_astra_low_effort_with_temperature() -> None:
    await _gpt_6_low_effort_with_temperature("gpt-6.3-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.3-astra")
async def test_openai_gpt_6_3_astra_max_reasoning_effort() -> None:
    await _gpt_6_max_effort("gpt-6.3-astra")


@skip_if_no_openai
@skip_if_no_openai_model("gpt-6.3-astra")
async def test_openai_gpt_6_3_astra_reasoning_removed_warns() -> None:
    await _gpt_6_2_reasoning_removed_warns("gpt-6.3-astra")


async def _gpt_6_2_reasoning_removed_warns(model_name: str) -> None:
    """Editing a message before replayed reasoning makes the API remove it, and we warn.

    Turn 1 produces a reasoning item; turn 2 replays it after an edited user
    message, which GPT-6.2 and later report as a prefix_mismatch removal.
    """
    from unittest.mock import patch

    model = get_model(
        f"openai/{model_name}", config=GenerateConfig(reasoning_effort="medium")
    )
    prompt = "Find all real solutions of 3*x^3 - 5*x = 1 to 3 decimal places."
    first = await model.generate(input=[ChatMessageUser(content=prompt)])
    content = first.choices[0].message.content
    assert isinstance(content, list)
    assert any(c.type == "reasoning" for c in content), "turn 1 produced no reasoning"

    with patch("inspect_ai.model._providers.openai_responses.warn_once") as mock_warn:
        second = await model.generate(
            input=[
                ChatMessageUser(content=prompt + " Show your working."),
                first.choices[0].message,
                ChatMessageUser(content="Now add 9 to the largest solution."),
            ]
        )
    assert len(second.completion) >= 1
    messages = [call.args[1] for call in mock_warn.call_args_list]
    assert any(
        "removed replayed reasoning" in m and "(reason: prefix_mismatch)" in m
        for m in messages
    )


# -- skip_if_no_openai_model gate (no network) --


class _FakeOpenAIClient:
    """Stands in for openai.AsyncOpenAI: `models.retrieve` raises `error` if set."""

    def __init__(self, error: Exception | None) -> None:
        self._error = error
        self.models = self
        self.closed = False

    async def retrieve(self, model: str) -> None:
        if self._error is not None:
            raise self._error

    async def close(self) -> None:
        self.closed = True


def _install_fake_openai(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> list[_FakeOpenAIClient]:
    import openai
    from test_helpers import utils

    clients: list[_FakeOpenAIClient] = []

    def make_client(*args: object, **kwargs: object) -> _FakeOpenAIClient:
        clients.append(_FakeOpenAIClient(error))
        return clients[-1]

    monkeypatch.setattr(openai, "AsyncOpenAI", make_client)
    monkeypatch.setattr(utils, "_openai_model_access", {})
    return clients


def _openai_api_error(status: int, code: str | None) -> Exception:
    # openai >= 3 is built on httpx2, so its errors expect httpx2 responses
    import httpx2
    import openai

    request = httpx2.Request("GET", "https://api.openai.com/v1/models/gpt-6-astra")
    response = httpx2.Response(status, request=request)
    message = f"Error code: {status} - {code}"
    body = {"code": code}
    if status == 404:
        return openai.NotFoundError(message, response=response, body=body)
    if status == 403:
        return openai.PermissionDeniedError(message, response=response, body=body)
    return openai.AuthenticationError(message, response=response, body=body)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_openai_api_error(404, "model_not_found"), id="model_not_found"),
        pytest.param(_openai_api_error(403, None), id="permission_denied"),
    ],
)
async def test_skip_if_no_openai_model_skips_without_access(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    clients = _install_fake_openai(monkeypatch, error)
    ran = False

    @skip_if_no_openai_model("gpt-6-astra")
    async def gated() -> None:
        nonlocal ran
        ran = True

    with pytest.raises(pytest.skip.Exception, match="no access to model gpt-6-astra"):
        await gated()
    assert not ran
    assert [c.closed for c in clients] == [True]


async def test_skip_if_no_openai_model_runs_with_access_and_probes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients = _install_fake_openai(monkeypatch, None)
    runs = 0

    @skip_if_no_openai_model("gpt-6-astra")
    async def gated() -> None:
        nonlocal runs
        runs += 1

    await gated()
    await gated()
    assert runs == 2
    assert len(clients) == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_openai_api_error(401, "invalid_api_key"), id="bad_key"),
        # a 404 that isn't model_not_found (e.g. a gateway without /models)
        pytest.param(_openai_api_error(404, None), id="endpoint_not_found"),
    ],
)
async def test_skip_if_no_openai_model_propagates_other_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    clients = _install_fake_openai(monkeypatch, error)

    @skip_if_no_openai_model("gpt-6-astra")
    async def gated() -> None:
        pass

    # the error must not be cached: a bad key or an outage re-probes on the
    # next test (or flaky retry) instead of poisoning the per-process cache
    for _ in range(2):
        with pytest.raises(type(error)):
            await gated()
    assert [c.closed for c in clients] == [True, True]


@skip_if_no_openai
async def test_openai_computer_tool_result_without_screenshot() -> None:
    """A computer tool result with no image (e.g. a tool error) must not 400.

    OpenAI's computer_call_output can only carry a screenshot, so a placeholder
    is sent in its place. A corrupt placeholder was rejected with "The image
    data you provided does not represent a valid image."
    """
    model = get_model("openai/gpt-5.4")
    tools = [computer()]
    user = ChatMessageUser(content="Take a screenshot of the desktop.")

    output = await model.generate(
        [user], tools=tools, tool_choice=ToolFunction(name="computer")
    )
    assert output.message.tool_calls
    tool_call = output.message.tool_calls[0]

    error = ChatMessageTool(
        content="Error: the display is not available",
        tool_call_id=tool_call.id,
        function=tool_call.function,
    )
    output = await model.generate([user, output.message, error], tools=tools)
    assert output.error is None


class _AzureRequests:
    """Records the auth headers of requests sent to a stand-in for Azure OpenAI."""

    def __init__(self, status: list[int] | None = None) -> None:
        self.status = status or []
        self.auth: list[tuple[str | None, str | None]] = []
        self.headers: httpx2.Headers = httpx2.Headers()
        self.http_client = httpx2.AsyncClient(
            transport=httpx2.MockTransport(self._respond)
        )

    def _respond(self, request: httpx2.Request) -> httpx2.Response:
        self.headers = request.headers
        self.auth.append(
            (request.headers.get("authorization"), request.headers.get("api-key"))
        )
        status = self.status.pop(0) if self.status else 200
        if status != 200:
            return httpx2.Response(status, json={"error": {"message": "expired"}})
        return httpx2.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    def model(
        self,
        name: str = "openai/azure/gpt-4o",
        memoize: bool = False,
        **model_args: Any,
    ) -> Model:
        return get_model(
            name,
            base_url="https://test.openai.azure.com",
            memoize=memoize,
            http_client=self.http_client,
            max_retries=0,
            **model_args,
        )


@pytest.fixture
def azure_credentials_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No API keys in the environment, and a stand-in for managed identity."""
    for var in (
        "OPENAI_API_KEY",
        "AZUREAI_OPENAI_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_AD_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "inspect_ai.model._providers.openai.resolve_azure_token_provider",
        lambda provider_name: lambda: "managed-identity",
    )


async def _azure_ad_token() -> str:
    return "my-token"


@pytest.mark.parametrize(
    "credential",
    [
        {"azure_ad_token": "my-token"},
        {"azure_ad_token_provider": lambda: "my-token"},
        {"azure_ad_token_provider": _azure_ad_token},
    ],
    ids=["token", "provider", "async-provider"],
)
async def test_azure_ad_credential_is_sent(
    azure_credentials_env: None,
    monkeypatch: pytest.MonkeyPatch,
    credential: dict[str, Any],
) -> None:
    """A caller's Azure AD credential is used rather than a key from the environment."""
    for var in ("AZUREAI_OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(var, "env-key")
    requests = _AzureRequests()
    async with requests.model(
        default_headers={"x-project-id": "my-project"}, **credential
    ) as model:
        await model.generate("hello")
        assert requests.headers["x-project-id"] == "my-project"

        model.api.initialize()
        await model.generate("hello")
        assert requests.headers["x-project-id"] == "my-project"
    assert requests.auth == [("Bearer my-token", None)] * 2


@pytest.mark.parametrize("as_provider", [False, True])
async def test_azure_ad_credential_is_kept_on_refresh(
    azure_credentials_env: None, monkeypatch: pytest.MonkeyPatch, as_provider: bool
) -> None:
    """A key from a hook is not sent, and a provider's new token is."""
    from inspect_ai.model._providers.openai import OpenAIAPI

    monkeypatch.setattr("inspect_ai.hooks._hooks.has_api_key_override", lambda: True)
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key", lambda var, value: "hook-key"
    )
    token = "old-token"
    requests = _AzureRequests(status=[401])
    async with requests.model(
        **(
            {"azure_ad_token_provider": lambda: token}
            if as_provider
            else {"azure_ad_token": token}
        )
    ) as model:
        assert isinstance(model.api, OpenAIAPI)
        with pytest.raises(openai.AuthenticationError) as ex:
            await model.api.client.chat.completions.create(
                model="gpt-4o", messages=[{"role": "user", "content": "hello"}]
            )
        token = "new-token"
        await model.before_retry(ex.value)
        await model.generate("hello")
        model.api.initialize()
        await model.generate("hello")
    refreshed = "Bearer new-token" if as_provider else "Bearer old-token"
    assert requests.auth == [
        ("Bearer old-token", None),
        (refreshed, None),
        (refreshed, None),
    ]


@pytest.mark.parametrize(
    "credentials",
    [
        {"api_key": "my-key", "azure_ad_token": "my-token"},
        {"azure_ad_token": "my-token", "azure_ad_token_provider": lambda: "my-token"},
    ],
    ids=["key-and-token", "token-and-provider"],
)
def test_azure_rejects_two_credentials(
    azure_credentials_env: None, credentials: dict[str, Any]
) -> None:
    with pytest.raises(openai.OpenAIError, match="mutually exclusive"):
        _AzureRequests().model(**credentials)


@pytest.mark.parametrize(
    "name,env,model_args,auth",
    [
        ("openai/azure/gpt-4o", {}, {}, ("Bearer managed-identity", None)),
        (
            "openai/azure/gpt-4o",
            {"AZUREAI_OPENAI_API_KEY": "env-key"},
            {"azure_ad_token": None},
            (None, "env-key"),
        ),
        ("openai/azure/gpt-4o", {}, {"api_key": "my-key"}, (None, "my-key")),
        ("openai/gpt-4o", {"OPENAI_API_KEY": "env-key"}, {}, ("Bearer env-key", None)),
    ],
    ids=["identity", "none-args", "explicit-key", "not-azure"],
)
async def test_openai_auth_without_azure_ad_credential(
    azure_credentials_env: None,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    env: dict[str, str],
    model_args: dict[str, Any],
    auth: tuple[str | None, str | None],
) -> None:
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    requests = _AzureRequests()
    async with requests.model(name, **model_args) as model:
        await model.generate("hello")
    assert requests.auth == [auth]


def test_azure_ad_token_provider_must_be_a_function(
    azure_credentials_env: None,
) -> None:
    with pytest.raises(PrerequisiteError, match="must be a function"):
        _AzureRequests().model(azure_ad_token_provider="my-token")


async def test_azure_ad_token_providers_do_not_share_a_model(
    azure_credentials_env: None,
) -> None:
    requests = _AzureRequests()
    for token in ("a", "b"):
        model = requests.model(
            memoize=True, azure_ad_token_provider=lambda token=token: token
        )
        await model.generate("hello")
    assert requests.auth == [("Bearer a", None), ("Bearer b", None)]


@task
def _hello_task() -> Task:
    return Task(dataset=[Sample(input="hello", target="ok")])


@pytest.fixture
def azure_requests(
    azure_credentials_env: None, monkeypatch: pytest.MonkeyPatch
) -> _AzureRequests:
    """Records the requests of models that an eval or a retry creates."""
    requests = _AzureRequests()
    monkeypatch.setenv("AZUREAI_OPENAI_API_KEY", "env-key")
    monkeypatch.setenv("AZUREAI_OPENAI_BASE_URL", "https://test.openai.azure.com")
    monkeypatch.setattr(
        "inspect_ai.model._providers.openai.DefaultAsyncHttpxClient",
        lambda **kwargs: httpx2.AsyncClient(
            transport=httpx2.MockTransport(requests._respond)
        ),
    )
    return requests


def _eval_with_token_provider(log_dir: Path) -> EvalLog:
    return eval(
        _hello_task(),
        model="openai/azure/gpt-4o",
        model_args={"azure_ad_token_provider": lambda: "my-token"},
        log_dir=str(log_dir),
    )[0]


@dataclass
class _DataclassTokenProvider:
    value: str

    def __call__(self) -> str:
        return self.value


class _PydanticTokenProvider(BaseModel):
    value: str

    def __call__(self) -> str:
        return self.value


@pytest.mark.parametrize(
    "provider_type", [_DataclassTokenProvider, _PydanticTokenProvider]
)
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_azure_ad_token_provider_is_not_written_to_logs(
    azure_requests: _AzureRequests,
    tmp_path: Path,
    log_format: Literal["eval", "json"],
    provider_type: type[_DataclassTokenProvider] | type[_PydanticTokenProvider],
) -> None:
    """A provider with fields is logged as `None`, as a plain function is."""
    model = get_model(
        "openai/azure/gpt-4o",
        azure_ad_token_provider=provider_type(value="my-token"),
    )
    log = eval(
        _hello_task(),
        model=model,
        model_roles={"grader": model},
        log_dir=str(tmp_path),
        log_format=log_format,
    )[0]
    assert azure_requests.auth == [("Bearer my-token", None)]

    assert "my-token" not in written_text(tmp_path)
    logged = read_eval_log(log.location).eval
    assert logged.model_args == {"azure_ad_token_provider": None}
    assert logged.model_roles is not None
    grader = logged.model_roles["grader"]
    assert isinstance(grader, ModelConfig)
    assert grader.args == {"azure_ad_token_provider": None}


async def test_azure_ad_token_provider_of_none_sends_no_request(
    azure_requests: _AzureRequests,
) -> None:
    """The error fits a caller who passes `None` as well as a model from a log."""
    model = get_model("openai/azure/gpt-4o", azure_ad_token_provider=None)
    with pytest.raises(PrerequisiteError) as ex:
        await model.generate("hello")
    message = str(ex.value)
    assert "Pass a function that returns a token" in message
    assert "If the model was created from an eval log" in message
    assert azure_requests.auth == []


@pytest.mark.parametrize("command", [False, True])
def test_retry_without_azure_ad_token_provider_sends_no_request(
    azure_requests: _AzureRequests, tmp_path: Path, command: bool
) -> None:
    """A model created from a log doesn't fall back to another credential."""
    from inspect_ai._cli.eval import eval_retry_command

    azure_requests.status = [401]
    log = _eval_with_token_provider(tmp_path / "eval")
    assert log.status == "error"

    retry_dir = str(tmp_path / "retry")
    if command:
        CliRunner().invoke(eval_retry_command, [log.location, "--log-dir", retry_dir])
    else:
        eval_retry(log, log_dir=retry_dir)
    retried = read_eval_log(list_eval_logs(retry_dir)[0])
    assert retried.status == "error"
    assert retried.error is not None
    assert "azure_ad_token_provider is None" in retried.error.message
    assert azure_requests.auth == [("Bearer my-token", None)]


def test_log_with_azure_ad_token_provider_can_be_scored(
    azure_requests: _AzureRequests, tmp_path: Path
) -> None:
    """A scorer that doesn't call the model doesn't need its credential."""
    log = _eval_with_token_provider(tmp_path)
    scored = score(log, match())
    assert scored.results is not None
    assert scored.results.scores[0].metrics["accuracy"].value == 1
    assert azure_requests.auth == [("Bearer my-token", None)]
