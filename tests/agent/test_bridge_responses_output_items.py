"""Responses-API output items the agent bridge hands back to a scaffold."""

from __future__ import annotations

from typing import Any

import pytest
from test_helpers.message_ids import edited_id

from inspect_ai._util.content import ContentReasoning, ContentText, ContentToolUse
from inspect_ai.agent._agent import AgentState
from inspect_ai.agent._bridge._errors import BridgePolicyError, provider_error_payload
from inspect_ai.agent._bridge.responses import inspect_responses_api_request
from inspect_ai.agent._bridge.responses_impl import (
    messages_from_responses_input,
    responses_output_items_from_assistant_message,
)
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.agent._bridge.util import (
    default_code_execution_providers,
    internal_web_search_providers,
)
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._model import Model, get_model
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
)
from inspect_ai.tool._tool_call import ToolCall


def test_server_tool_use_items_with_empty_id_get_unique_item_ids() -> None:
    """Server tool use content with `id=""` (google, mistral) gets a minted item id."""
    message = ChatMessageAssistant(
        content=[
            ContentToolUse(
                tool_type="web_search",
                id="",
                name="web_search",
                arguments='{"type": "search", "query": "inspect"}',
                result="",
            ),
            ContentToolUse(
                tool_type="web_search",
                id="",
                name="web_search",
                arguments='{"type": "search", "query": "aisi"}',
                result="",
            ),
            ContentToolUse(
                tool_type="code_execution",
                id="",
                name="python",
                arguments="print(1)",
                result="1",
            ),
            ContentToolUse(
                tool_type="code_execution",
                id="",
                name="python",
                arguments="print(2)",
                result="2",
            ),
        ]
    )

    items = responses_output_items_from_assistant_message(message)

    assert [item.type for item in items] == [
        "web_search_call",
        "web_search_call",
        "code_interpreter_call",
        "code_interpreter_call",
    ]
    ids = [item.id for item in items]
    assert all(isinstance(item_id, str) and item_id for item_id in ids)
    assert len(set(ids)) == 4


def _reply(kind: str) -> ChatMessageAssistant:
    """A generated reply that the bridge serializes as Responses items of `kind`."""
    match kind:
        case "message":
            return ChatMessageAssistant(content="hello")
        case "refusal":
            return ChatMessageAssistant(content=[ContentText(text="no", refusal=True)])
        case "reasoning":
            return ChatMessageAssistant(
                content=[
                    ContentReasoning(reasoning="think", signature="sig"),
                    ContentText(text="hello"),
                ]
            )
        case "web_search_call":
            return ChatMessageAssistant(
                content=[
                    ContentToolUse(
                        tool_type="web_search",
                        id="ws_1",
                        name="search",
                        arguments='{"type": "search", "query": "inspect"}',
                        result="",
                    ),
                    # a provider's own form, as Anthropic and Google give it
                    ContentToolUse(
                        tool_type="web_search",
                        id="ws_2",
                        name="web_search",
                        arguments='{"query": "aisi"}',
                        result="[]",
                    ),
                    ContentToolUse(
                        tool_type="web_search",
                        id="ws_3",
                        name="web_search",
                        arguments="inspect evals",
                        result="",
                    ),
                ]
            )
        case "code_interpreter_call":
            return ChatMessageAssistant(
                content=[
                    ContentToolUse(
                        tool_type="code_execution",
                        id="ci_1",
                        name="code_interpreter_call",
                        arguments="print(1)",
                        result="1",
                    ),
                    # Anthropic code execution, and a failed run
                    ContentToolUse(
                        tool_type="code_execution",
                        id="srvtoolu_1",
                        name="bash_code_execution",
                        arguments='{"command": "echo 2"}',
                        result='{"stdout": "2"}',
                        error="failed",
                    ),
                    ContentText(text="ran it"),
                ]
            )
        case "mcp_list_tools":
            return ChatMessageAssistant(
                content=[
                    ContentToolUse(
                        tool_type="mcp_call",
                        id="mcpl_1",
                        name="mcp_list_tools",
                        context="server",
                        arguments="",
                        result='[{"name": "echo", "input_schema": {}}]',
                    )
                ]
            )
        case "mcp_call":
            return ChatMessageAssistant(
                content=[
                    ContentToolUse(
                        tool_type="mcp_call",
                        id="mcp_1",
                        name="echo",
                        context="server",
                        arguments='{"text": "hi"}',
                        result="hi",
                    ),
                    ContentToolUse(
                        tool_type="mcp_call",
                        id="mcp_2",
                        name="echo",
                        context="server",
                        arguments='{"text": "oops"}',
                        result="",
                        error="failed",
                    ),
                ]
            )
        case "function_call":
            return ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(id="call_1", function="read_file", arguments={"path": "a"})
                ],
            )
        case "custom_tool_call":
            return ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        function="apply_patch",
                        arguments={"input": "*** Begin Patch"},
                        type="custom",
                    )
                ],
            )
        case "computer_call":
            return ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        function="computer",
                        arguments={"actions": [{"action": "screenshot"}]},
                    )
                ],
            )
        case "tool_search_call":
            return ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        function="tool_search",
                        arguments={"query": "files"},
                    )
                ],
            )
    raise AssertionError(kind)


def _results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The scaffold's answer to each client-run call in `items`."""
    results: list[dict[str, Any]] = []
    for item in items:
        match item["type"]:
            case "function_call":
                results.append(
                    {
                        "type": "function_call_output",
                        "call_id": item["call_id"],
                        "output": "1",
                    }
                )
            case "custom_tool_call":
                results.append(
                    {
                        "type": "custom_tool_call_output",
                        "call_id": item["call_id"],
                        "output": "done",
                    }
                )
            case "computer_call":
                results.append(
                    {
                        "type": "computer_call_output",
                        "call_id": item["call_id"],
                        "output": {
                            "type": "computer_screenshot",
                            "image_url": "data:image/png;base64,iVBORw0KGgo=",
                        },
                    }
                )
            case "tool_search_call":
                results.append(
                    {
                        "type": "tool_search_output",
                        "call_id": item["call_id"],
                        "execution": "client",
                        "status": "completed",
                        "tools": [],
                    }
                )
    return results


EMITTED_KINDS = [
    "message",
    "refusal",
    "reasoning",
    "web_search_call",
    "code_interpreter_call",
    "mcp_list_tools",
    "mcp_call",
    "function_call",
    "custom_tool_call",
    "computer_call",
    "tool_search_call",
]


@pytest.mark.parametrize("kind", EMITTED_KINDS)
async def test_request_handler_returns_and_continues_each_emitted_item(
    kind: str,
) -> None:
    """Every item type the bridge hands a Responses scaffold can be handed out and sent back.

    The handler parses its own output items to recognize the reply when the
    scaffold sends it back, so an item type the input parser rejects fails
    the first request, not only a continued one.
    """
    # usage is set so mockllm doesn't estimate it (which downloads an encoding)
    usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    done = ModelOutput.from_content("mockllm/model", "done")
    done.usage = usage
    model = get_model(
        "mockllm/model",
        memoize=False,
        custom_outputs=[
            ModelOutput(
                model="mockllm/model",
                choices=[
                    ChatCompletionChoice(message=_reply(kind), stop_reason="stop")
                ],
                usage=usage,
            ),
            done,
        ],
    )
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="go")]),
        model_aliases={"scaffold": model},
    )
    tools = [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read a file.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        }
    ]

    async def request(input: list[dict[str, Any]]) -> list[dict[str, Any]]:
        response = await inspect_responses_api_request(
            {"model": "scaffold", "input": input, "tools": tools},
            None,
            internal_web_search_providers(),
            default_code_execution_providers(),
            bridge,
        )
        return [item.model_dump(exclude_none=True) for item in response.output]

    history: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    items = await request(history)
    expected = "message" if kind in ("refusal", "reasoning") else kind
    assert expected in [item["type"] for item in items]
    generated = bridge.state.output.message

    history += [*items, *_results(items), {"role": "user", "content": "continue"}]
    assert [item["type"] for item in await request(history)] == ["message"]

    # the reply sent back is placed: it keeps its generated id, or an id
    # derived from it for the dialect's wire form
    sent = next(m for m in bridge.state.messages if isinstance(m, ChatMessageAssistant))
    assert sent.id in (generated.id, edited_id(generated.id, sent))


def test_messages_from_responses_input_resolves_item_reference() -> None:
    """`item_reference` expands to its stored output item before assistant grouping."""
    stored_message: dict[str, Any] = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": "Searching docs for the release codename.",
                "annotations": [],
                "logprobs": [],
            }
        ],
    }
    output_items: dict[str, Any] = {"msg_1": stored_message}
    input_items: list[Any] = [
        {"role": "user", "content": "What is the release codename?"},
        {"type": "item_reference", "id": "msg_1"},
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "search_files",
            "arguments": '{"query": "release codename"}',
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "docs/notes.md:2: codename=aurora",
        },
    ]

    messages = messages_from_responses_input(
        input_items,
        tools=[],
        output_items=output_items,
    )

    assert len(messages) == 3
    assert isinstance(messages[0], ChatMessageUser)
    assert isinstance(messages[1], ChatMessageAssistant)
    assert messages[1].text == "Searching docs for the release codename."
    assert messages[1].tool_calls is not None
    assert len(messages[1].tool_calls) == 1
    assert messages[1].tool_calls[0].id == "call_1"
    assert messages[1].tool_calls[0].function == "search_files"
    assert isinstance(messages[2], ChatMessageTool)
    assert messages[2].tool_call_id == "call_1"
    assert messages[2].function == "search_files"


def test_messages_from_responses_input_unknown_item_reference_raises() -> None:
    """An unknown `item_reference` raises a 400 BridgePolicyError naming `store: false`."""
    with pytest.raises(BridgePolicyError, match=r"store:\s*false") as exc_info:
        messages_from_responses_input(
            [
                {"role": "user", "content": "What is the release codename?"},
                {"type": "item_reference", "id": "msg_unknown"},
            ],
            tools=[],
        )
    assert "msg_unknown" in str(exc_info.value)
    assert provider_error_payload(exc_info.value)["status"] == 400


async def test_request_handler_resolves_item_reference_across_steps() -> None:
    """Bridge stores emitted output items by id and resolves `item_reference` on later turns."""
    usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    step1_assistant = ChatMessageAssistant(
        content="I will search the repository for the release codename.",
        tool_calls=[
            ToolCall(
                id="call_1",
                function="search_files",
                arguments={"query": "release codename"},
            )
        ],
    )
    step2_assistant = ChatMessageAssistant(
        content="Checking one more file.",
        tool_calls=[
            ToolCall(
                id="call_2",
                function="search_files",
                arguments={"query": "version"},
            )
        ],
    )
    step3_done = ModelOutput.from_content("mockllm/model", "The codename is aurora.")
    step3_done.usage = usage

    seen_inputs: list[list[ChatMessage]] = []

    async def record_filter(
        model: Model,
        input: list[ChatMessage],
        tools: list[Any],
        tool_choice: Any,
        config: Any,
    ) -> ModelOutput | None:
        seen_inputs.append(list(input))
        return None

    model = get_model(
        "mockllm/model",
        memoize=False,
        custom_outputs=[
            ModelOutput(
                model="mockllm/model",
                choices=[
                    ChatCompletionChoice(
                        message=step1_assistant, stop_reason="tool_calls"
                    )
                ],
                usage=usage,
            ),
            ModelOutput(
                model="mockllm/model",
                choices=[
                    ChatCompletionChoice(
                        message=step2_assistant, stop_reason="tool_calls"
                    )
                ],
                usage=usage,
            ),
            step3_done,
        ],
    )
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="What is the release codename?")]),
        filter=record_filter,
        model_aliases={"scaffold": model},
    )
    tools = [
        {
            "type": "function",
            "name": "search_files",
            "description": "Search files.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        }
    ]

    async def request(input_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        response = await inspect_responses_api_request(
            {"model": "scaffold", "input": input_items, "tools": tools},
            None,
            internal_web_search_providers(),
            default_code_execution_providers(),
            bridge,
        )
        return [item.model_dump(exclude_none=True) for item in response.output]

    # Step 1: bridge returns assistant text message + function_call with distinct item ids
    step1_items = await request(
        [{"role": "user", "content": "What is the release codename?"}]
    )
    msg_item = next(item for item in step1_items if item["type"] == "message")
    fc_item = next(item for item in step1_items if item["type"] == "function_call")
    first_generated = bridge.state.output.message

    # Step 2: client replaces the assistant message with an item_reference (Vercel AI SDK shape)
    step2_input: list[dict[str, Any]] = [
        {"role": "user", "content": "What is the release codename?"},
        {"type": "item_reference", "id": msg_item["id"]},
        fc_item,
        {
            "type": "function_call_output",
            "call_id": fc_item["call_id"],
            "output": [{"type": "input_text", "text": "docs/notes.md:2: aurora"}],
        },
    ]
    step2_items = await request(step2_input)
    msg2_item = next(item for item in step2_items if item["type"] == "message")
    fc2_item = next(item for item in step2_items if item["type"] == "function_call")

    # Model on step 2 received the preserved assistant text combined with the tool call
    step2_asst = next(m for m in seen_inputs[1] if isinstance(m, ChatMessageAssistant))
    assert step2_asst.text == "I will search the repository for the release codename."
    assert step2_asst.tool_calls is not None
    assert step2_asst.tool_calls[0].id == "call_1"

    # Step 3: referencing both step 1's message and step 2's message + function_call via item_reference
    step3_input: list[dict[str, Any]] = [
        *step2_input,
        {"type": "item_reference", "id": msg2_item["id"]},
        {"type": "item_reference", "id": fc2_item["id"]},
        {
            "type": "function_call_output",
            "call_id": fc2_item["call_id"],
            "output": "v1.0",
        },
    ]
    step3_items = await request(step3_input)
    assert [item["type"] for item in step3_items] == ["message"]

    # Both referenced turns are preserved cleanly in bridge state with stable ids
    assistant_msgs = [
        m for m in bridge.state.messages if isinstance(m, ChatMessageAssistant)
    ]
    assert (
        assistant_msgs[0].text
        == "I will search the repository for the release codename."
    )
    assert assistant_msgs[0].id in (
        first_generated.id,
        edited_id(first_generated.id, assistant_msgs[0]),
    )
    assert assistant_msgs[1].text == "Checking one more file."
    assert assistant_msgs[1].tool_calls is not None
    assert assistant_msgs[1].tool_calls[0].id == "call_2"


async def test_request_handler_rejects_unknown_item_reference() -> None:
    """An unknown `item_reference` id on a bridge request raises BridgePolicyError."""
    usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    done = ModelOutput.from_content("mockllm/model", "done")
    done.usage = usage
    model = get_model("mockllm/model", memoize=False, custom_outputs=[done])
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="go")]),
        model_aliases={"scaffold": model},
    )

    with pytest.raises(BridgePolicyError, match=r"store:\s*false"):
        await inspect_responses_api_request(
            {
                "model": "scaffold",
                "input": [
                    {"role": "user", "content": "go"},
                    {"type": "item_reference", "id": "missing_item_id"},
                ],
            },
            None,
            internal_web_search_providers(),
            default_code_execution_providers(),
            bridge,
        )
