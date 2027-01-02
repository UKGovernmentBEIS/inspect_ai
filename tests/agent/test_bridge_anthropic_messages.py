import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import pytest
from anthropic.types import ThinkingBlockParam

from inspect_ai._util.content import ContentDocument
from inspect_ai.agent._bridge.anthropic_api_impl import (
    anthropic_system_to_texts,
    base_64_data,
    content_block_to_contents,
    messages_from_anthropic_input,
    tools_from_anthropic_tools,
)
from inspect_ai.agent._bridge.util import (
    internal_web_search_providers,
    resolve_bridge_web_search,
)
from inspect_ai.model._chat_message import (
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._message_ids import content_hash
from inspect_ai.model._providers.anthropic import (
    DEFER_LOADING_TOOL_OPTION,
    AnthropicAPI,
    message_block_params,
)
from inspect_ai.tool import WebSearchProviders
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_util import tool_to_tool_info

if TYPE_CHECKING:
    from inspect_ai.model import GenerateFilter


@pytest.mark.anyio
async def test_inline_system_role_str_content() -> None:
    """Claude 4.8+ clients may send role="system" inside the messages array."""
    messages = await messages_from_anthropic_input(
        [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "system", "content": "<system-reminder>note</system-reminder>"},
            {"role": "user", "content": "continue"},
        ],
        tools=[],
    )
    assert [type(m) for m in messages] == [
        ChatMessageUser,
        ChatMessageAssistant,
        ChatMessageSystem,
        ChatMessageUser,
    ]
    assert messages[2].text == "<system-reminder>note</system-reminder>"


@pytest.mark.anyio
async def test_inline_system_role_block_content() -> None:
    messages = await messages_from_anthropic_input(
        [
            {"role": "user", "content": "hello"},
            {
                "role": "system",
                "content": [{"type": "text", "text": "reminder"}],
            },
        ],
        tools=[],
    )
    assert isinstance(messages[1], ChatMessageSystem)
    assert messages[1].text == "reminder"


@pytest.mark.anyio
async def test_inline_system_role_multi_block_content() -> None:
    """A role="system" turn with multiple blocks keeps one message per block."""
    messages = await messages_from_anthropic_input(
        [
            {"role": "user", "content": "hello"},
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": "x-anthropic-billing-header: abc"},
                    {"type": "text", "text": "instructions"},
                ],
            },
        ],
        tools=[],
    )
    assert [type(m) for m in messages] == [
        ChatMessageUser,
        ChatMessageSystem,
        ChatMessageSystem,
    ]
    assert messages[1].text == "x-anthropic-billing-header: abc"
    assert messages[2].text == "instructions"


@pytest.mark.anyio
async def test_inline_text_document_round_trip() -> None:
    [content] = content_block_to_contents(
        cast(
            Any,
            {
                "type": "document",
                "source": {
                    "type": "text",
                    "data": "hello inline document",
                    "media_type": "text/plain",
                },
            },
        )
    )
    assert isinstance(content, ContentDocument)
    assert content.document.startswith("data:text/plain;base64,")

    blocks = await message_block_params(content)
    block = cast(dict[str, Any], blocks[0])
    source = cast(dict[str, Any], block["source"])
    assert source == {
        "type": "text",
        "data": "hello inline document",
        "media_type": "text/plain",
    }


def test_file_image_source_raises() -> None:
    with pytest.raises(RuntimeError, match="Unsupported image source type: file"):
        content_block_to_contents(
            cast(
                Any,
                {"type": "image", "source": {"type": "file", "file_id": "file_123"}},
            )
        )


def test_file_document_source_raises() -> None:
    with pytest.raises(RuntimeError, match="Unsupported document source type: file"):
        content_block_to_contents(
            cast(
                Any,
                {"type": "document", "source": {"type": "file", "file_id": "file_123"}},
            )
        )


def test_browser_state_block_raises() -> None:
    with pytest.raises(
        RuntimeError, match="Unsupported content block type: browser_state"
    ):
        content_block_to_contents(cast(Any, {"type": "browser_state"}))


def test_anthropic_system_to_texts_preserves_block_boundaries() -> None:
    """Blocks stay separate so a header block can't be glued to instructions."""
    assert anthropic_system_to_texts(None) == []
    assert anthropic_system_to_texts("") == []
    assert anthropic_system_to_texts("plain") == ["plain"]
    assert anthropic_system_to_texts(
        [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
    ) == ["a", "b"]
    # empty blocks contribute no system message
    assert anthropic_system_to_texts(
        [{"type": "text", "text": "a"}, {"type": "text", "text": ""}]
    ) == ["a"]
    # non-text blocks are ignored
    assert anthropic_system_to_texts(
        [{"type": "image"}, {"type": "text", "text": "a"}]
    ) == ["a"]


def test_anthropic_system_header_block_not_glued_to_instructions() -> None:
    """Regression: a metadata header block must not absorb the real prompt.

    Claude Code's auto-mode classifier sends ``system`` as
    ``[billing-header, monitor-prompt, session-context]``. The Anthropic API
    consumes a system block starting with ``x-anthropic-*-header:`` as request
    metadata and DROPS that block, so concatenating the blocks made the API
    discard the monitor prompt too -- the classifier then had no instructions
    and no verdict grammar, and fail-closed on every action.
    """
    header = "x-anthropic-billing-header: cc_version=2.1.205; cc_entrypoint=sdk-cli;"
    prompt = "You are a security monitor for autonomous AI coding agents."
    context = "## Session Context"
    texts = anthropic_system_to_texts(
        [
            {"type": "text", "text": header},
            {"type": "text", "text": prompt},
            {"type": "text", "text": context},
        ]
    )
    assert texts == [header, prompt, context]
    # the header must stand alone: nothing else may ride along in its block
    assert texts[0] == header
    assert prompt not in texts[0]


@pytest.mark.anyio
async def test_unexpected_input_parameter_error_includes_value() -> None:
    """An unhandled user content block reports the offending block, not '{c}'."""
    block: ThinkingBlockParam = {
        "type": "thinking",
        "thinking": "hmm",
        "signature": "sig",
    }
    with pytest.raises(RuntimeError) as exc_info:
        await messages_from_anthropic_input(
            [{"role": "user", "content": [block]}],
            tools=[],
        )
    assert "thinking" in str(exc_info.value)
    assert "{c}" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["Timed out.", ""])
async def test_error_result_forms_give_one_error(text: str) -> None:
    """An `is_error` result as a string, a list, or a list with empty text blocks is one error."""
    block = [{"type": "text", "text": text}] if text else []
    empty = {"type": "text", "text": ""}
    forms: list[Any] = [
        text,
        block,
        [empty, *block, empty],
        [empty, *block, empty, empty],
    ]
    results = []
    for form in forms:
        [_, result] = await messages_from_anthropic_input(
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "c", "name": "f", "input": {}}
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "c",
                            "is_error": True,
                            "content": form,
                        }
                    ],
                },
            ],
            tools=[],
        )
        assert isinstance(result, ChatMessageTool) and result.error is not None
        results.append(result)
    assert {result.error.message for result in results if result.error} == {text}
    assert len({content_hash(result) for result in results}) == 1


def test_base_64_data_error_includes_value() -> None:
    """A non-str, non-stream image source reports its value, not '{data}'."""
    with pytest.raises(RuntimeError) as exc_info:
        base_64_data(Path("/tmp/image.png"))
    assert "/tmp/image.png" in str(exc_info.value)
    assert "{data}" not in str(exc_info.value)


# --- impl-level: request `system` becomes leading system messages ------------


class _CapturedMessages(Exception):
    """Sentinel carrying the messages the impl handed to generation."""

    def __init__(self, messages: list[Any]) -> None:
        self.messages = messages


async def _request_impl_messages(
    monkeypatch: pytest.MonkeyPatch, json_data: dict[str, Any]
) -> list[Any]:
    """Run inspect_anthropic_api_request_impl and capture its inspect messages."""
    import inspect_ai.agent._bridge.anthropic_api_impl as impl
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.types import AgentBridge

    async def capture(
        bridge: Any, model: Any, messages: Any, *args: Any, **kwargs: Any
    ) -> Any:
        raise _CapturedMessages(messages)

    monkeypatch.setattr(impl, "bridge_generate", capture)
    bridge = AgentBridge(state=AgentState(messages=[]), allow_client_model_names=True)
    with pytest.raises(_CapturedMessages) as exc_info:
        await impl.inspect_anthropic_api_request_impl(
            {
                "model": "mockllm/model",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "hello"}],
                **json_data,
            },
            headers=None,
            web_search=None,
            code_execution=None,
            bridge=bridge,
        )
    return exc_info.value.messages


@pytest.mark.anyio
async def test_request_impl_no_system(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = await _request_impl_messages(monkeypatch, {})
    assert [type(m) for m in messages] == [ChatMessageUser]


@pytest.mark.anyio
async def test_request_impl_string_system(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = await _request_impl_messages(monkeypatch, {"system": "be helpful"})
    assert [type(m) for m in messages] == [ChatMessageSystem, ChatMessageUser]
    assert messages[0].text == "be helpful"


@pytest.mark.anyio
async def test_request_impl_single_block_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = await _request_impl_messages(
        monkeypatch, {"system": [{"type": "text", "text": "be helpful"}]}
    )
    assert [type(m) for m in messages] == [ChatMessageSystem, ChatMessageUser]
    assert messages[0].text == "be helpful"


@pytest.mark.anyio
async def test_request_impl_multi_block_system_preserves_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One leading system message per Anthropic system block, in order."""
    messages = await _request_impl_messages(
        monkeypatch,
        {
            "system": [
                {"type": "text", "text": "x-anthropic-billing-header: abc"},
                {"type": "text", "text": "you are a security classifier"},
                {"type": "text", "text": "session context"},
            ]
        },
    )
    assert [type(m) for m in messages] == [
        ChatMessageSystem,
        ChatMessageSystem,
        ChatMessageSystem,
        ChatMessageUser,
    ]
    assert [m.text for m in messages[:3]] == [
        "x-anthropic-billing-header: abc",
        "you are a security classifier",
        "session context",
    ]


def test_anthropic_usage_forwards_thinking_tokens() -> None:
    """Bridge clients read thinking tokens from usage.output_tokens_details.

    Extended-thinking clients size and meter reasoning off this field, so
    dropping it makes a thinking response indistinguishable from a plain one.
    """
    from inspect_ai.agent._bridge.anthropic_api_impl import anthropic_usage
    from inspect_ai.model._model_output import ModelUsage

    usage = anthropic_usage(
        ModelUsage(
            input_tokens=100,
            output_tokens=500,
            total_tokens=600,
            reasoning_tokens=412,
        )
    )

    assert usage.output_tokens_details is not None
    assert usage.output_tokens_details.thinking_tokens == 412
    # breakout of output_tokens, not added on top
    assert usage.output_tokens == 500


def test_anthropic_usage_omits_thinking_tokens_when_absent() -> None:
    """No reasoning means no thinking-token detail rather than a bogus zero."""
    from inspect_ai.agent._bridge.anthropic_api_impl import anthropic_usage
    from inspect_ai.model._model_output import ModelUsage

    usage = anthropic_usage(ModelUsage(input_tokens=10, output_tokens=20))

    assert usage.output_tokens_details is None


def test_anthropic_usage_forwards_thinking_tokens_beta() -> None:
    """Beta bridge clients also read thinking tokens from output_tokens_details.

    Mirrors test_anthropic_usage_forwards_thinking_tokens for the beta=True
    path, which must return BetaUsage carrying a BetaOutputTokensDetails.
    """
    from anthropic.types.beta import BetaOutputTokensDetails, BetaUsage

    from inspect_ai.agent._bridge.anthropic_api_impl import anthropic_usage
    from inspect_ai.model._model_output import ModelUsage

    usage = anthropic_usage(
        ModelUsage(
            input_tokens=100,
            output_tokens=500,
            total_tokens=600,
            reasoning_tokens=412,
        ),
        beta=True,
    )

    assert isinstance(usage, BetaUsage)
    assert usage.output_tokens_details is not None
    assert isinstance(usage.output_tokens_details, BetaOutputTokensDetails)
    assert usage.output_tokens_details.thinking_tokens == 412
    # breakout of output_tokens, not added on top
    assert usage.output_tokens == 500


def test_anthropic_usage_omits_thinking_tokens_when_absent_beta() -> None:
    """No reasoning means no thinking-token detail rather than a bogus zero."""
    from inspect_ai.agent._bridge.anthropic_api_impl import anthropic_usage
    from inspect_ai.model._model_output import ModelUsage

    usage = anthropic_usage(ModelUsage(input_tokens=10, output_tokens=20), beta=True)

    assert usage.output_tokens_details is None


# the providers a bridge resolves by default, and the raw default before resolution
DEFAULT_WEB_SEARCH = pytest.mark.parametrize(
    "providers",
    [
        resolve_bridge_web_search(True, default_grant=False),
        internal_web_search_providers(),
    ],
    ids=["resolved", "raw"],
)


def _bridged_web_search_params(
    client_tool: dict[str, Any],
    providers: WebSearchProviders | None,
    model_name: str = "claude-opus-5",
) -> list[Any] | None:
    """The web tools the provider sends for a client's web_search declaration."""
    tools = tools_from_anthropic_tools(
        [cast(Any, client_tool)], None, providers, None, False
    )
    assert len(tools) == 1
    tool = tools[0]
    tool_info = tool if isinstance(tool, ToolInfo) else tool_to_tool_info(tool)
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    return api.web_search_tool_params(tool_info)


@DEFAULT_WEB_SEARCH
def test_bridge_preserves_claude_code_web_search_version(
    providers: WebSearchProviders | None,
) -> None:
    # the tool Claude Code's WebSearch sends with a forced tool_choice
    params = _bridged_web_search_params(
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 8},
        providers,
    )
    assert params == [
        {"name": "web_fetch", "type": "web_fetch_20250910", "max_uses": 8},
        {"name": "web_search", "type": "web_search_20250305", "max_uses": 8},
    ]


@DEFAULT_WEB_SEARCH
def test_bridge_preserves_client_latest_web_search_version(
    providers: WebSearchProviders | None,
) -> None:
    # honoured even on a model whose default is the older version
    params = _bridged_web_search_params(
        {"type": "web_search_20260209", "name": "web_search"},
        providers,
        model_name="claude-sonnet-4-5",
    )
    assert params == [
        {"name": "web_fetch", "type": "web_fetch_20260209"},
        {"name": "web_search", "type": "web_search_20260209"},
    ]


@DEFAULT_WEB_SEARCH
def test_bridge_unknown_web_search_version_uses_provider_choice(
    providers: WebSearchProviders | None,
) -> None:
    params = _bridged_web_search_params(
        {"type": "web_search_20990101", "name": "web_search"}, providers
    )
    assert params is not None
    assert [param["type"] for param in params] == [
        "web_fetch_20260209",
        "web_search_20260209",
    ]


@pytest.mark.parametrize("as_list", [False, True])
async def test_assistant_multiple_internal_blocks(as_list: bool) -> None:
    from anthropic.types import MessageParam

    from inspect_ai._util.content import ContentText
    from inspect_ai.model._internal import content_internal_tag

    text = (
        "first"
        + content_internal_tag({"a": 1})
        + content_internal_tag({"b": 2})
        + "last"
    )
    item = cast(
        MessageParam,
        {
            "role": "assistant",
            "content": [{"type": "text", "text": text}] if as_list else text,
        },
    )
    [message] = await messages_from_anthropic_input([item], tools=[])
    assert message.content == [
        ContentText(text="first", internal={"a": 1}),
        ContentText(text="", internal={"b": 2}),
        ContentText(text="last"),
    ]


@pytest.mark.parametrize("tool_result", [False, True])
async def test_user_and_tool_result_multiple_internal_blocks(tool_result: bool) -> None:
    from anthropic.types import MessageParam, TextBlockParam, ToolResultBlockParam

    from inspect_ai._util.content import ContentText
    from inspect_ai.model._internal import content_internal_tag

    text = (
        "first"
        + content_internal_tag({"a": 1})
        + "second"
        + content_internal_tag({"b": 2})
    )
    block = TextBlockParam(type="text", text=text)
    content: list[TextBlockParam | ToolResultBlockParam] = (
        [
            ToolResultBlockParam(
                type="tool_result", tool_use_id="call_1", content=[block]
            )
        ]
        if tool_result
        else [block]
    )
    param: MessageParam = {"role": "user", "content": content}
    [message] = await messages_from_anthropic_input([param], tools=[])
    assert isinstance(message, ChatMessageTool if tool_result else ChatMessageUser)
    assert message.content == [
        ContentText(text="first", internal={"a": 1}),
        ContentText(text="second", internal={"b": 2}),
    ]


# --- reasoning and empty text survive the client's echo (#6448) -------------


async def _bridge_response_blocks(
    monkeypatch: pytest.MonkeyPatch, output_message: ChatMessageAssistant
) -> list[dict[str, Any]]:
    """Run the impl with `output_message` as the model output; return its blocks."""
    import inspect_ai.agent._bridge.anthropic_api_impl as impl
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._model_output import ChatCompletionChoice, ModelOutput

    async def generate(*args: Any, **kwargs: Any) -> Any:
        output = ModelOutput(
            model="mockllm/model",
            choices=[ChatCompletionChoice(message=output_message, stop_reason="stop")],
        )
        return output, None

    monkeypatch.setattr(impl, "bridge_generate", generate)
    bridge = AgentBridge(state=AgentState(messages=[]), allow_client_model_names=True)
    response = await impl.inspect_anthropic_api_request_impl(
        {
            "model": "mockllm/model",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers=None,
        web_search=None,
        code_execution=None,
        bridge=bridge,
    )
    return [
        block.model_dump(mode="json", exclude_none=True) for block in response.content
    ]


@pytest.mark.parametrize(
    "reasoning",
    [
        pytest.param(
            {"reasoning": "Check the file first.", "internal": "reasoning_content"},
            id="reasoning_content",
        ),
        pytest.param(
            {"reasoning": "Plan it.", "signature": 'sig "quoted"'},
            id="signature",
        ),
        pytest.param(
            {"reasoning": "hidden", "redacted": True},
            id="redacted-without-signature",
        ),
    ],
)
async def test_bridge_reasoning_round_trips_through_client_echo(
    monkeypatch: pytest.MonkeyPatch, reasoning: dict[str, Any]
) -> None:
    """Non-Anthropic reasoning and empty text come back as they went out."""
    from inspect_ai._util.content import ContentReasoning, ContentText

    original = ChatMessageAssistant(
        content=[ContentReasoning(**reasoning), ContentText(text="")]
    )
    blocks = await _bridge_response_blocks(monkeypatch, original)
    assert all(block["type"] == "text" for block in blocks)

    [echoed] = await messages_from_anthropic_input(
        [{"role": "assistant", "content": cast(Any, blocks)}], tools=[]
    )
    assert echoed.content == original.content


async def test_bridge_echo_splits_think_tag_from_surrounding_text() -> None:
    """Text around a `<think>` tag in one block becomes separate text items."""
    from inspect_ai._util.content import ContentReasoning, ContentText

    [message] = await messages_from_anthropic_input(
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "before\n<think>\nr\n</think>\nafter"},
                    {"type": "text", "text": "plain"},
                ],
            }
        ],
        tools=[],
    )
    assert message.content == [
        ContentText(text="before"),
        ContentReasoning(reasoning="r"),
        ContentText(text="after"),
        ContentText(text="plain"),
    ]


async def test_bridge_echo_split_think_tag_keeps_tool_call_replay_order() -> None:
    """A tool call after a split `<think>` block replays after the split items."""
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    [message] = await messages_from_anthropic_input(
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "before\n<think>\nr\n</think>\nafter"},
                    {
                        "type": "tool_use",
                        "id": "call_1",
                        "name": "bash",
                        "input": {"cmd": "ls"},
                    },
                    {"type": "text", "text": "done"},
                ],
            }
        ],
        tools=[],
    )
    assert isinstance(message, ChatMessageAssistant)

    replay = await assistant_message_block_params(message)
    assert [block.get("text", block["type"]) for block in replay] == [
        "before",
        "<think>r</think>",
        "after",
        "tool_use",
        "done",
    ]


async def test_bridge_echo_restores_only_an_exact_no_content_block() -> None:
    """A `NO_CONTENT` block before a tool call becomes empty text; other text stays."""
    from inspect_ai._util.content import ContentText

    [message] = await messages_from_anthropic_input(
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "(no content)"},
                    {"type": "text", "text": "It said (no content)."},
                    {
                        "type": "tool_use",
                        "id": "call_1",
                        "name": "bash",
                        "input": {"cmd": "ls"},
                    },
                ],
            }
        ],
        tools=[],
    )
    assert isinstance(message, ChatMessageAssistant)
    assert message.content == [
        ContentText(text=""),
        ContentText(text="It said (no content)."),
    ]
    assert [call.function for call in message.tool_calls or []] == ["bash"]


async def test_reasoning_without_thinking_block_stays_plain_text_for_anthropic() -> (
    None
):
    """Outside the bridge, foreign reasoning is still sent to Claude as plain text."""
    from inspect_ai._util.content import ContentReasoning

    reasoning = ContentReasoning(reasoning="thought", internal="reasoning_content")
    assert await message_block_params(reasoning) == [
        {"type": "text", "text": "<think>thought</think>"}
    ]


# --- client tool input_schema reaches the Anthropic provider as declared ------

# keywords JSONSchema doesn't model: oneOf, const, minItems (issue #6962)
CLIENT_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["sources"],
    "properties": {
        "sources": {
            "type": "array",
            "minItems": 1,
            "items": {
                "oneOf": [
                    {
                        "type": "object",
                        "required": ["kind", "url"],
                        "properties": {
                            "kind": {"type": "string", "const": "url"},
                            "url": {"type": "string"},
                        },
                    }
                ]
            },
        },
        "mode": {"type": "string", "enum": ["fast", "slow"]},
    },
}


def _sse_text_reply(model: str) -> str:
    import json

    usage = {"input_tokens": 1, "output_tokens": 1}
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "usage": usage,
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": "ok"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": usage,
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


async def _bridged_wire_tools(
    filter: "GenerateFilter | None" = None,
) -> list[dict[str, Any]]:
    """Send a bridged request declaring `CLIENT_TOOL_SCHEMA` and return the wire tools."""
    import json

    import httpx2

    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.anthropic_api_impl import (
        inspect_anthropic_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model import get_model

    model_name = "claude-sonnet-4-5"
    requests: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_sse_text_reply(model_name),
        )

    model = get_model(
        f"anthropic/{model_name}",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        memoize=False,
    )
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        filter=filter,
        model=str(model),
    )
    bridge.model_aliases = {model_name: model}
    await inspect_anthropic_api_request_impl(
        json_data={
            "model": model_name,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {
                    "name": "fetch",
                    "description": "d",
                    "input_schema": CLIENT_TOOL_SCHEMA,
                }
            ],
        },
        headers=None,
        web_search=None,
        code_execution=None,
        bridge=bridge,
    )

    assert len(requests) == 1
    return cast(list[dict[str, Any]], requests[0]["tools"])


def _as_sent(schema: dict[str, Any]) -> dict[str, Any]:
    """A client schema as Inspect sends it.

    `ToolParams` defaults `additionalProperties` to false, as it does for every
    tool, so a schema that leaves it out is sent with it set.
    """
    return {**schema, "additionalProperties": schema.get("additionalProperties", False)}


async def test_bridge_sends_client_tool_input_schema_as_declared() -> None:
    """A bridged client tool's schema reaches the Anthropic API with every keyword."""
    [tool] = await _bridged_wire_tools()
    assert tool["name"] == "fetch"
    assert tool["input_schema"] == _as_sent(CLIENT_TOOL_SCHEMA)


async def test_bridge_filter_parameter_edit_keeps_client_tool_input_schema() -> None:
    """A bridge filter's parameter edit is sent with the keywords Inspect doesn't model."""
    from inspect_ai.model import GenerateInput, Model
    from inspect_ai.model._chat_message import ChatMessage
    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool._tool_choice import ToolChoice

    async def narrow_mode(
        model: Model,
        messages: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput | GenerateInput | None:
        [tool] = tools
        parameters = tool.parameters.model_copy(deep=True)
        parameters.properties["mode"].enum = ["fast"]
        return GenerateInput(
            messages,
            [tool.model_copy(update={"parameters": parameters})],
            tool_choice,
            config,
        )

    [tool] = await _bridged_wire_tools(filter=narrow_mode)
    expected = copy.deepcopy(CLIENT_TOOL_SCHEMA)
    expected["properties"]["mode"]["enum"] = ["fast"]
    assert tool["input_schema"] == _as_sent(expected)


def test_tool_params_send_unmodelled_schema_keywords() -> None:
    """The Anthropic provider sends schema keywords `JSONSchema` doesn't model."""
    from inspect_ai.model._generate_config import GenerateConfig

    [bridged] = tools_from_anthropic_tools(
        [{"name": "fetch", "description": "d", "input_schema": CLIENT_TOOL_SCHEMA}],
        None,
        None,
        None,
        False,
    )
    assert isinstance(bridged, ToolInfo)
    assert bridged.options is None
    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    [param] = api.tool_params_for_tool_info(bridged, GenerateConfig())
    assert cast(Any, param)["input_schema"] == _as_sent(CLIENT_TOOL_SCHEMA)


def test_tool_params_send_client_null_const() -> None:
    """A client keyword set to null, such as `const: null`, reaches the wire."""
    from inspect_ai.model._generate_config import GenerateConfig

    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"a": {"const": None}},
        "required": ["a"],
    }
    [bridged] = tools_from_anthropic_tools(
        [{"name": "pick", "description": "d", "input_schema": schema}],
        None,
        None,
        None,
        False,
    )
    assert isinstance(bridged, ToolInfo)
    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    [param] = api.tool_params_for_tool_info(bridged, GenerateConfig())
    assert cast(Any, param)["input_schema"] == _as_sent(schema)


def test_bridged_tool_sends_only_modelled_keywords_to_openai() -> None:
    """A bridged Anthropic tool routed to OpenAI gets only modelled keywords."""
    from inspect_ai.model._openai import openai_chat_tool_param

    [bridged] = tools_from_anthropic_tools(
        [{"name": "fetch", "description": "d", "input_schema": CLIENT_TOOL_SCHEMA}],
        None,
        None,
        None,
        False,
    )
    assert isinstance(bridged, ToolInfo)
    param = cast(Any, openai_chat_tool_param(bridged))
    assert param["function"]["parameters"] == {
        "type": "object",
        "required": ["sources"],
        "properties": {
            "sources": {"type": "array", "items": {}},
            "mode": {"type": "string", "enum": ["fast", "slow"]},
        },
        "additionalProperties": False,
    }


def test_bridged_tool_round_trips_through_log_json() -> None:
    """A bridged tool reads back from the log JSON with the same parameters.

    Replay rebuilds tools from the log, so a field that serializes differently
    from how it was set would make the replayed request differ from the live one.
    """
    [bridged] = tools_from_anthropic_tools(
        [{"name": "fetch", "description": "d", "input_schema": CLIENT_TOOL_SCHEMA}],
        None,
        None,
        None,
        False,
    )
    assert isinstance(bridged, ToolInfo)
    again = ToolInfo.model_validate_json(bridged.model_dump_json(exclude_none=True))
    assert again.model_dump() == bridged.model_dump()


def test_tool_params_for_pydantic_arg_tool_send_only_modelled_keywords() -> None:
    """A Python tool with pydantic args sends the schema Inspect generates.

    Pydantic's own keywords (`title`, `minItems`, a `discriminator` pointing
    into inlined `$defs`) are not added to the Anthropic `input_schema`.
    """
    from typing import Literal, Union

    from pydantic import BaseModel, Field

    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.tool import tool

    class Cat(BaseModel):
        kind: Literal["cat"] = "cat"

    class Dog(BaseModel):
        kind: Literal["dog"] = "dog"

    class Args(BaseModel):
        pet: Union[Cat, Dog] = Field(discriminator="kind")
        tags: list[str] = Field(min_length=1)

    @tool
    def adopt():
        async def execute(args: Args) -> str:
            """Adopt a pet.

            Args:
                args: Who to adopt.
            """
            return "ok"

        return execute

    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    [param] = api.tool_params_for_tool_info(
        tool_to_tool_info(adopt()), GenerateConfig()
    )
    assert cast(Any, param)["input_schema"] == {
        "type": "object",
        "properties": {
            "args": {
                "type": "object",
                "description": "Who to adopt.",
                "properties": {
                    "pet": {},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["pet", "tags"],
                "additionalProperties": False,
            }
        },
        "required": ["args"],
        "additionalProperties": False,
    }


# keywords set to null, at every place a schema can nest: a JSONSchema field
# (`items`, `anyOf`, `properties`, `additionalProperties`), an extra keyword
# (`$defs`, `oneOf`) and the top-level ToolParams
NULL_KEYWORD_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "$comment": None,
    "$defs": {"nothing": {"const": None, "default": None}},
    "required": ["pick"],
    "properties": {
        "pick": {"const": None},
        "maybe": {"type": ["string", "null"], "enum": ["a", None], "default": None},
        "list": {"type": "array", "items": {"const": None, "examples": [None]}},
        "any": {"anyOf": [{"const": None}, {"type": "string", "const": "x"}]},
        "one": {"oneOf": [{"const": None}, {"$ref": "#/$defs/nothing"}]},
        "map": {
            "type": "object",
            "properties": {"inner": {"const": None}},
            "additionalProperties": {"const": None},
        },
    },
    "additionalProperties": False,
}


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_bridged_tool_null_keywords_round_trip_through_eval_log(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    """A tool declaration rebuilt from a saved log matches the live one.

    Runs a real eval whose agent declares a tool through the Anthropic bridge,
    then reads the log back. Keywords set to null (`const: null`) must survive,
    or the declaration rebuilt from the log differs from the one the model got.
    """
    import json

    from anthropic import AsyncAnthropic

    from inspect_ai import Task, eval
    from inspect_ai.agent import Agent, AgentState, agent, agent_bridge
    from inspect_ai.dataset import Sample
    from inspect_ai.event._model import ModelEvent
    from inspect_ai.log import read_eval_log
    from inspect_ai.model import GenerateInput, Model
    from inspect_ai.model._chat_message import ChatMessage
    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool._tool_choice import ToolChoice
    from inspect_ai.util._json import json_schema_dump

    live: list[ToolInfo] = []

    async def capture(
        model: Model,
        messages: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput | GenerateInput | None:
        live.extend(tool.model_copy(deep=True) for tool in tools)
        return None

    @agent
    def declares_tool() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge(state, filter=capture) as bridge:
                async with AsyncAnthropic(api_key="unused") as client:
                    await client.messages.create(
                        model="inspect",
                        max_tokens=64,
                        messages=[{"role": "user", "content": "hi"}],
                        tools=[
                            {
                                "name": "pick",
                                "description": "d",
                                "input_schema": NULL_KEYWORD_TOOL_SCHEMA,
                            }
                        ],
                    )
            return bridge.state

        return execute

    [log] = eval(
        Task(dataset=[Sample(input="hi")], solver=declares_tool()),
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format=log_format,
    )
    assert log.status == "success", log.error
    [live_tool] = live
    # the live declaration carries every null keyword the client wrote
    wire = json_schema_dump(live_tool.parameters, include_extra=True)
    assert wire == NULL_KEYWORD_TOOL_SCHEMA | {
        "properties": NULL_KEYWORD_TOOL_SCHEMA["properties"]
        | {"maybe": {"type": ["string", "null"], "enum": ["a", None]}}
    }

    saved = read_eval_log(log.location)
    assert saved.samples
    events = [e for e in saved.samples[0].events if isinstance(e, ModelEvent)]
    assert events
    for event in events:
        [saved_tool] = event.tools
        assert saved_tool == live_tool
        assert json_schema_dump(saved_tool.parameters, include_extra=True) == wire

    if log_format == "eval":
        # the chunked layout the viewer reads writes events with its own dump
        import zipfile

        from inspect_ai.log._recorders.chunked import convert_eval_logs_to_chunked

        convert_eval_logs_to_chunked(log.location, str(tmp_path / "chunked"))
        [chunked] = (tmp_path / "chunked").glob("*.eval")
        with zipfile.ZipFile(chunked) as zf:
            chunked_events = [
                item
                for name in zf.namelist()
                if "/events/" in name and name.endswith(".json")
                for item in json.loads(zf.read(name))
                if isinstance(item, dict) and item.get("event") == "model"
            ]
        assert len(chunked_events) == len(events)
        for chunked_event in chunked_events:
            [chunked_tool] = chunked_event["tools"]
            assert ToolInfo.model_validate(chunked_tool) == live_tool

    # the events dataframe reads the same JSON
    from inspect_ai.analysis import EventInfo, ModelEventColumns, events_df

    df = events_df(
        log.location,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
    )
    [tools_json] = df["model_event_tools"].dropna().unique()
    [df_tool] = json.loads(tools_json)
    assert df_tool["parameters"]["properties"]["pick"] == {"const": None}
    assert df_tool["parameters"]["$comment"] is None


def test_bridge_keeps_client_defer_loading() -> None:
    """A tool Claude Code defers for tool search reaches the API still deferred."""
    from inspect_ai.model._generate_config import GenerateConfig

    schema: dict[str, Any] = {"type": "object", "properties": {}}
    loaded, deferred = tools_from_anthropic_tools(
        [
            {"name": "ToolSearch", "description": "d", "input_schema": schema},
            cast(
                Any,
                {
                    "name": "mcp__dummy__get_vpop",
                    "description": "d",
                    "input_schema": schema,
                    "defer_loading": True,
                },
            ),
        ],
        None,
        None,
        None,
        False,
    )
    assert isinstance(loaded, ToolInfo) and isinstance(deferred, ToolInfo)
    assert loaded.options is None
    assert deferred.options == {DEFER_LOADING_TOOL_OPTION: True}

    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    [loaded_param] = api.tool_params_for_tool_info(loaded, GenerateConfig())
    [deferred_param] = api.tool_params_for_tool_info(deferred, GenerateConfig())
    assert "defer_loading" not in loaded_param
    assert cast(Any, deferred_param)["defer_loading"] is True


@pytest.mark.anyio
async def test_custom_content_document_converts_all_blocks() -> None:
    from inspect_ai._util.content import ContentImage, ContentText

    messages = await messages_from_anthropic_input(
        [
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "content",
                            "content": [
                                {"type": "text", "text": "c1"},
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "url",
                                        "url": "https://example.com/chart.png",
                                    },
                                },
                                {"type": "text", "text": "c2"},
                                {"type": "text", "text": "c3"},
                            ],
                        },
                    },
                    {"type": "text", "text": "q"},
                ],
            }
        ],
        tools=[],
    )
    assert isinstance(messages[0], ChatMessageUser)
    assert messages[0].content == [
        ContentText(text="c1"),
        ContentImage(image="https://example.com/chart.png"),
        ContentText(text="c2"),
        ContentText(text="c3"),
        ContentText(text="q"),
    ]


def test_custom_content_document_empty_and_string() -> None:
    from inspect_ai._util.content import ContentText

    assert (
        content_block_to_contents(
            cast(
                Any,
                {"type": "document", "source": {"type": "content", "content": []}},
            )
        )
        == []
    )
    assert content_block_to_contents(
        cast(
            Any,
            {"type": "document", "source": {"type": "content", "content": "plain"}},
        )
    ) == [ContentText(text="plain")]
