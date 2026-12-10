"""Tests for Anthropic's advisor server tool (`advisor_20260301`).

The advisor's blocks (`server_tool_use` named `advisor` and
`advisor_tool_result`) are opaque server artifacts: the redacted variant
carries encrypted advice that must be replayed unchanged. These tests cover
reading them from a reply and from scaffold history, replaying them verbatim,
the beta header, and reading a client's advisor declaration. Inspect doesn't
run the advisor: the agent bridges refuse it (see test_bridge_tool_grants.py).
"""

import json
from typing import Any, cast

import httpx2
import pytest
from anthropic._models import construct_type
from anthropic.types import Message

from inspect_ai._util.content import ContentData, ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.agent._bridge.anthropic_api_impl import (
    tools_from_anthropic_tools,
)
from inspect_ai.model import (
    ChatMessageAssistant,
    get_model,
    messages_from_anthropic,
    model_output_from_anthropic,
)
from inspect_ai.model._providers.anthropic import (
    AnthropicAPI,
    assistant_message_blocks,
    content_and_tool_calls_from_assistant_content_blocks,
    init_sample_anthropic_assistant_internal,
    message_param,
    pad_server_tool_blocks_for_token_counting,
)
from inspect_ai.tool._tool_info import ToolInfo

EXECUTOR = "claude-sonnet-5-5"
ADVISOR_BETA = "advisor-tool-2026-03-01"
ADVISOR_TOOL: dict[str, Any] = {
    "type": "advisor_20260301",
    "name": "advisor",
    "model": "claude-opus-5-5",
    "max_uses": 3,
    "caching": {"type": "ephemeral", "ttl": "5m"},
}

ADVISOR_USE: dict[str, Any] = {
    "type": "server_tool_use",
    "id": "srvtoolu_01",
    "name": "advisor",
    "input": {},
    "caller": {"type": "direct"},
}

REDACTED_RESULT: dict[str, Any] = {
    "type": "advisor_tool_result",
    "tool_use_id": "srvtoolu_01",
    "content": {
        "type": "advisor_redacted_result",
        "encrypted_content": "EqQBCkYIBRgCKkB0opaque+base64==",
        "stop_reason": "end_turn",
    },
}

PLAINTEXT_RESULT: dict[str, Any] = {
    "type": "advisor_tool_result",
    "tool_use_id": "srvtoolu_01",
    "content": {
        "type": "advisor_result",
        "text": "Check the edge cases first.",
        "stop_reason": "end_turn",
    },
}

ERROR_RESULT: dict[str, Any] = {
    "type": "advisor_tool_result",
    "tool_use_id": "srvtoolu_01",
    "content": {"type": "advisor_tool_result_error", "error_code": "max_uses_exceeded"},
}

RESULTS = pytest.mark.parametrize(
    "result",
    [REDACTED_RESULT, PLAINTEXT_RESULT, ERROR_RESULT],
    ids=["redacted", "plaintext", "error"],
)


def _reply(content: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "msg_advisor",
        "type": "message",
        "role": "assistant",
        "model": EXECUTOR,
        "content": content,
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }


def _turn(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"type": "text", "text": "Let me ask."},
        ADVISOR_USE,
        result,
        {"type": "text", "text": "Done."},
    ]


def _replayed(blocks: list[Any]) -> list[dict[str, Any]]:
    """Blocks as sent, less unset fields and the provider's own cache marks."""
    return [
        {
            k: v
            for k, v in (b if isinstance(b, dict) else b.model_dump()).items()
            if v is not None and k != "cache_control"
        }
        for b in blocks
    ]


@RESULTS
async def test_advisor_reply_round_trips(result: dict[str, Any]) -> None:
    """A reply's advisor blocks are kept and replayed unchanged, in place."""
    init_sample_anthropic_assistant_internal()
    # the non-beta client's lenient parse, as the provider and sentinel get it
    message = cast(Message, construct_type(value=_reply(_turn(result)), type_=Message))
    output = await model_output_from_anthropic(message)

    assert sum(isinstance(c, ContentData) for c in output.message.content) == 2
    param = await message_param(output.message)
    assert _replayed(cast(list[Any], param["content"])) == _turn(result)


@RESULTS
async def test_advisor_history_round_trips(result: dict[str, Any]) -> None:
    """Scaffold history with advisor blocks reads and replays unchanged."""
    init_sample_anthropic_assistant_internal()
    messages = await messages_from_anthropic(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": cast(Any, _turn(result))},
            {"role": "user", "content": "go on"},
        ]
    )
    assistant = messages[1]
    assert isinstance(assistant, ChatMessageAssistant)
    assert [type(c) for c in assistant.content] == [
        ContentText,
        ContentData,
        ContentData,
        ContentText,
    ]

    # the provider's replay of the turn
    param = await message_param(assistant)
    assert _replayed(cast(list[Any], param["content"])) == _turn(result)

    # the bridge's reply blocks for the turn
    blocks = await assistant_message_blocks(assistant, beta=True)
    assert _replayed(blocks) == _turn(result)


async def test_advisor_use_pending_across_turns() -> None:
    """A use whose result arrives in a later message replays on its own."""
    init_sample_anthropic_assistant_internal()
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        cast(Any, [{"type": "text", "text": "thinking it over"}, ADVISOR_USE]), []
    )
    assert tool_calls is None
    param = await message_param(ChatMessageAssistant(content=content))
    assert _replayed(cast(list[Any], param["content"]))[-1] == ADVISOR_USE


def _sse(content: list[dict[str, Any]]) -> str:
    message = _reply([])
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": message},
        *(
            event
            for index, block in enumerate(content)
            for event in (
                {"type": "content_block_start", "index": index, "content_block": block},
                {"type": "content_block_stop", "index": index},
            )
        ),
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": message["usage"],
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


class _Upstream:
    """A mock Anthropic API that records requests and replies with an advisor turn."""

    def __init__(self, reply: list[dict[str, Any]]) -> None:
        self.reply = reply
        self.requests: list[httpx2.Request] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=_sse(self.reply),
            )
        return httpx2.Response(200, json=_reply(self.reply))

    def body(self, index: int) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.requests[index].content))

    def betas(self, index: int) -> list[str]:
        return self.requests[index].headers.get("anthropic-beta", "").split(",")


def test_advisor_declaration_read() -> None:
    """The shared parser reads an advisor declaration as written."""
    tools = tools_from_anthropic_tools(
        [cast(Any, ADVISOR_TOOL)], None, None, None, False
    )
    assert len(tools) == 1
    assert isinstance(tools[0], ToolInfo)
    assert tools[0].name == "advisor"
    assert tools[0].options == {"anthropic_advisor": ADVISOR_TOOL}


async def test_advisor_declaration_refused_by_provider() -> None:
    """Inspect doesn't run the advisor, so the provider won't send it."""
    upstream = _Upstream([])
    model = get_model(
        f"anthropic/{EXECUTOR}",
        api_key="test-key",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(upstream.respond)
        ),
        memoize=False,
    )
    tools = tools_from_anthropic_tools(
        [cast(Any, ADVISOR_TOOL)], None, None, None, False
    )
    with pytest.raises(PrerequisiteError, match="advisor"):
        await model.generate("hi", tools=tools)
    assert upstream.requests == []


async def test_advisor_history_without_tool_sends_beta() -> None:
    """History with advisor blocks needs the beta even with the tool removed."""
    upstream = _Upstream([{"type": "text", "text": "ok"}])
    model = get_model(
        f"anthropic/{EXECUTOR}",
        api_key="test-key",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(upstream.respond)
        ),
        memoize=False,
    )
    init_sample_anthropic_assistant_internal()
    history = await messages_from_anthropic(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": cast(Any, _turn(REDACTED_RESULT))},
            {"role": "user", "content": "go on"},
        ]
    )
    await model.generate(history)
    assert not upstream.body(0).get("tools")
    assert ADVISOR_BETA in upstream.betas(0)


async def test_advisor_count_tokens_sends_beta() -> None:
    """Token counting validates advisor blocks too, so it needs the beta."""
    upstream = _Upstream([])

    def respond(request: httpx2.Request) -> httpx2.Response:
        upstream.requests.append(request)
        return httpx2.Response(200, json={"input_tokens": 42})

    api = AnthropicAPI(
        model_name=EXECUTOR,
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    init_sample_anthropic_assistant_internal()
    history = await messages_from_anthropic(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": cast(Any, _turn(REDACTED_RESULT))},
        ]
    )
    assert await api.count_tokens(history) == 42
    assert ADVISOR_BETA in upstream.betas(0)


async def test_advisor_raw_reply_dict() -> None:
    """The public converter accepts a decoded JSON reply with advisor blocks."""
    init_sample_anthropic_assistant_internal()
    output = await model_output_from_anthropic(_reply(_turn(REDACTED_RESULT)))
    param = await message_param(output.message)
    assert _replayed(cast(list[Any], param["content"])) == _turn(REDACTED_RESULT)


async def test_advisor_raw_reply_dict_still_validated() -> None:
    """A malformed advisor block in a dict is still an error."""
    from pydantic import ValidationError

    broken = {**REDACTED_RESULT, "content": {"type": "advisor_redacted_result"}}
    with pytest.raises(ValidationError):
        await model_output_from_anthropic(_reply(_turn(broken)))


def test_token_count_pads_advisor_result_without_its_call() -> None:
    """A counted slice holding only the result gets a placeholder call first."""
    padded = pad_server_tool_blocks_for_token_counting(
        [{"role": "assistant", "content": cast(Any, [REDACTED_RESULT])}]
    )
    blocks = cast(list[dict[str, Any]], padded[0]["content"])
    assert [b["type"] for b in blocks] == ["server_tool_use", "advisor_tool_result"]
    assert blocks[0]["name"] == "advisor"
    assert blocks[0]["id"] == REDACTED_RESULT["tool_use_id"]


async def test_advisor_client_cache_marks_dropped() -> None:
    """A client's cache marks on advisor blocks are not replayed."""
    mark = {"cache_control": {"type": "ephemeral"}}
    init_sample_anthropic_assistant_internal()
    content, _ = content_and_tool_calls_from_assistant_content_blocks(
        cast(Any, [ADVISOR_USE | mark, REDACTED_RESULT | mark]), []
    )
    param = await message_param(ChatMessageAssistant(content=content))
    blocks = cast(list[dict[str, Any]], param["content"])
    assert all("cache_control" not in b for b in blocks[:-1])


CODE_CALLER = {"type": "code_execution_20260120", "tool_id": "srvtoolu_code"}


async def test_advisor_called_from_code_execution_refused() -> None:
    """An advisor call from code execution can't be replayed in order."""
    with pytest.raises(RuntimeError, match="code_execution_20260120"):
        content_and_tool_calls_from_assistant_content_blocks(
            cast(Any, [ADVISOR_USE | {"caller": CODE_CALLER}]), []
        )


async def test_plain_reply_dict_still_converts() -> None:
    """A reply dict without advisor blocks keeps the non-beta validation."""
    from anthropic.types import TextBlock

    reply = _reply([cast(Any, TextBlock(type="text", text="hello"))])
    reply["usage"] = {"input_tokens": "10", "output_tokens": "2"}
    output = await model_output_from_anthropic(reply)
    assert output.message.text == "hello"
    assert output.usage is not None
    assert output.usage.input_tokens == 10


async def test_advisor_pending_call_reply_dict() -> None:
    """A reply dict ending in an advisor call (no result yet) converts."""
    init_sample_anthropic_assistant_internal()
    output = await model_output_from_anthropic(
        _reply([{"type": "text", "text": "asking"}, ADVISOR_USE])
    )
    param = await message_param(output.message)
    assert _replayed(cast(list[Any], param["content"]))[-1] == ADVISOR_USE


@pytest.mark.parametrize(
    "block",
    [
        {k: v for k, v in REDACTED_RESULT.items() if k != "tool_use_id"},
        {**REDACTED_RESULT, "content": {"type": "advisor_redacted_result"}},
        {k: v for k, v in ADVISOR_USE.items() if k != "id"},
    ],
    ids=["result-no-tool-use-id", "result-no-encrypted-content", "use-no-id"],
)
async def test_malformed_advisor_history_refused(block: dict[str, Any]) -> None:
    """A malformed advisor block in history is an error where it is read."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        await messages_from_anthropic(
            [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": cast(Any, [block])},
            ]
        )


@pytest.mark.parametrize(
    "stop_reason", [{}, {"stop_reason": None}], ids=["absent", "explicit-null"]
)
async def test_advisor_raw_reply_dict_kept_as_given(
    stop_reason: dict[str, Any],
) -> None:
    """The reply's fields replay as given: none added, none dropped."""
    result = {
        **REDACTED_RESULT,
        "content": {
            "type": "advisor_redacted_result",
            "encrypted_content": "opaque==",
            **stop_reason,
        },
    }
    init_sample_anthropic_assistant_internal()
    output = await model_output_from_anthropic(_reply(_turn(result)))
    param = await message_param(output.message)
    assert cast(list[Any], param["content"])[2] == result


def _advisor_model(upstream: _Upstream) -> Any:
    return get_model(
        f"anthropic/{EXECUTOR}",
        api_key="test-key",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(upstream.respond)
        ),
        memoize=False,
    )


async def test_pending_advisor_call_refused_before_dispatch() -> None:
    """An advisor call with no result can't be resumed without the tool."""
    upstream = _Upstream([{"type": "text", "text": "ok"}])
    init_sample_anthropic_assistant_internal()
    history = await messages_from_anthropic(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": cast(Any, [ADVISOR_USE])},
        ]
    )
    with pytest.raises(PrerequisiteError, match="srvtoolu_01"):
        await _advisor_model(upstream).generate(history)
    assert upstream.requests == []


async def test_advisor_call_answered_in_a_later_message_is_sent() -> None:
    """A call whose result arrives in the next assistant message is complete."""
    upstream = _Upstream([{"type": "text", "text": "ok"}])
    init_sample_anthropic_assistant_internal()
    history = await messages_from_anthropic(
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": cast(Any, [ADVISOR_USE])},
            {"role": "assistant", "content": cast(Any, [REDACTED_RESULT])},
            {"role": "user", "content": "go on"},
        ]
    )
    await _advisor_model(upstream).generate(history)
    assert len(upstream.requests) == 1
