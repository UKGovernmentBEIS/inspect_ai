import base64
import enum
import json
from pathlib import Path
from textwrap import dedent
from typing import Any, Awaitable, Callable, Literal, cast

import pytest
from anthropic import NOT_GIVEN as ANTHROPIC_NOT_GIVEN
from anthropic import AsyncAnthropic
from anthropic.types import ToolChoiceAnyParam
from anthropic.types.beta import BetaUsage
from google import genai
from openai import NOT_GIVEN, AsyncOpenAI, BaseModel
from openai.types.chat import ChatCompletion
from test_helpers.utils import (
    skip_if_no_anthropic,
    skip_if_no_anthropic_package,
    skip_if_no_google,
    skip_if_no_openai,
    skip_if_no_openai_package,
)

from inspect_ai import Task, eval, eval_async, task
from inspect_ai._util.content import ContentReasoning, ContentToolUse
from inspect_ai.agent import Agent, AgentState, agent, agent_bridge
from inspect_ai.agent._bridge.google_api_impl import (
    _extract_model_parts,
    tools_from_google_tools,
)
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.agent._bridge.util import bridge_generate
from inspect_ai.dataset import Sample
from inspect_ai.event._model import ModelEvent
from inspect_ai.log._log import EvalLog
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import GenerateFilter, GenerateInput, Model, get_model
from inspect_ai.model._model_output import Logprob, Logprobs, ModelOutput, TopLogprob
from inspect_ai.model._openai import (
    messages_to_openai,
    openai_chat_tools,
)
from inspect_ai.model._openai_convert import model_output_from_openai
from inspect_ai.model._openai_responses import _tool_param_for_tool_info
from inspect_ai.model._openrouter_reasoning import (
    openrouter_reasoning_details_to_reasoning,
    reasoning_to_openrouter_reasoning_details,
)
from inspect_ai.model._prompt import user_prompt
from inspect_ai.scorer import includes
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool._tool_choice import ToolChoice
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_params import ToolParam, ToolParams
from inspect_ai.util._json import json_schema


@agent
def completions_agent(tools: bool) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(forward_generation_config=True):

            class Message(BaseModel):
                text: str

            async with AsyncOpenAI() as client:
                params: dict[str, Any] = dict(
                    model="inspect",
                    messages=await messages_to_openai(state.messages),
                    temperature=0.8,
                    stop=["foo"],
                    frequency_penalty=1,
                    presence_penalty=1.5,
                    seed=42,
                    n=3,
                    # logit bias types are out of sync w/ api docs
                    logit_bias=dict([(42, 10), (43, -10)]),
                    reasoning_effort="low",
                    timeout=200,
                    response_format=dict(
                        type="json_schema",
                        json_schema=dict(
                            name="message",
                            schema=json_schema(Message).model_dump(exclude_none=True),
                        ),
                    ),
                )
                if tools:
                    params["tools"] = openai_chat_tools([get_testing_tool_info()])
                    params["tool_choice"] = "auto"
                else:
                    params["logprobs"] = True
                    params["top_logprobs"] = 3

                completion = cast(
                    ChatCompletion, await client.chat.completions.create(**params)
                )

                message = ChatMessageAssistant(
                    content=completion.choices[0].message.content or "",
                    source="generate",
                )
                state.messages.append(message)
                state.output = ModelOutput.from_message(message)
                return state

    return execute


@agent
def raw_response_completions_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        from openai._legacy_response import LegacyAPIResponse

        async with agent_bridge(state) as bridge:
            async with AsyncOpenAI(api_key="inspect") as client:
                raw = await client.chat.completions.with_raw_response.create(
                    model="inspect",
                    messages=await messages_to_openai(state.messages),
                )
                assert isinstance(raw, LegacyAPIResponse)
                completion = raw.parse()
                bridge.state.output = await model_output_from_openai(completion)
        return bridge.state

    return execute


def check_openai_responses_log_json(log_json: str, tools: bool):
    assert r'"model": "gpt-6-luna"' in log_json
    assert r'"You are a dope model."' in log_json
    assert r'"max_output_tokens": 2048' in log_json
    assert r'"parallel_tool_calls": true' in log_json
    assert r'"effort": "low"' in log_json
    assert r'"summary": "auto"' in log_json
    assert r'"max_tool_calls": 5' in log_json
    assert r'"foo": "bar"' in log_json
    assert r'"prompt_cache_key": "42"' in log_json
    assert r'"prompt_cache_retention": "24h"' in log_json
    assert r'"safety_identifier": "42"' in log_json
    # the eval's configuration governs truncation, so the client's is withheld
    assert r'"truncation": "auto"' not in log_json
    if tools:
        assert r'"name": "testing_tool"' in log_json
        assert r'"tool_choice": "auto"' in log_json


BRIDGE_FILTER_RESPONSE = "5D1B6E79-C657-4C36-AC38-2032654D3879"


@agent
def bridge_filter_agent(type: Literal["output", "config"]) -> Agent:
    async def filter(
        model: str,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput | GenerateInput:
        if type == "output":
            return ModelOutput.from_content(model, BRIDGE_FILTER_RESPONSE)
        else:
            return GenerateInput(
                input, tools, tool_choice, GenerateConfig(temperature=0.5)
            )

    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state, filter=filter) as bridge:
            async with AsyncOpenAI() as client:
                await client.chat.completions.create(
                    model="inspect",
                    messages=await messages_to_openai(state.messages),
                )
            return bridge.state

    return execute


@agent
def responses_agent(tools: bool) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(forward_generation_config=True):
            async with AsyncOpenAI() as client:
                responses_tools = (
                    [
                        _tool_param_for_tool_info(
                            get_testing_tool_info(), "inspect", GenerateConfig()
                        )
                    ]
                    if tools
                    else NOT_GIVEN
                )
                tool_choice = "auto" if tools else NOT_GIVEN

                response = await client.responses.create(
                    model="inspect",
                    input="Write a one-sentence bedtime story about a unicorn.",
                    tools=responses_tools,
                    tool_choice=tool_choice,  # type: ignore[call-overload]
                    instructions="You are a dope model.",
                    max_output_tokens=2048,
                    parallel_tool_calls=True,
                    reasoning={"effort": "low", "summary": "auto"},
                    service_tier="default",
                    max_tool_calls=5,
                    metadata={"foo": "bar"},
                    prompt_cache_key="42",
                    prompt_cache_retention="24h",
                    safety_identifier="42",
                    truncation="auto",
                )

                message = ChatMessageAssistant(
                    content=response.output_text, source="generate"
                )
                state.messages.append(message)
                state.output = ModelOutput.from_message(message)
                return state

    return execute


@agent
def responses_web_search_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge():
            async with AsyncOpenAI() as client:
                response = await client.responses.create(
                    model="inspect",
                    tools=[
                        {
                            "type": "web_search",
                            "search_context_size": "low",
                        }
                    ],
                    # forced: the question is answerable from parametric
                    # knowledge, and under auto choice models sometimes skip
                    # the search (the test verifies bridge translation, not
                    # whether the model elects to search)
                    tool_choice="required",
                    input=user_prompt(state.messages).text,
                )

                message = ChatMessageAssistant(
                    content=response.output_text, source="generate"
                )
                state.messages.append(message)
                state.output = ModelOutput.from_message(message)
                return state

    return execute


@agent
def responses_code_interpreter_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge() as bridge:
            async with AsyncOpenAI() as client:
                await client.responses.create(
                    model="inspect",
                    tools=[
                        {
                            "type": "code_interpreter",
                            "container": {"type": "auto", "memory_limit": "1g"},
                        }
                    ],
                    input=user_prompt(state.messages).text,
                )

            return bridge.state

    return execute


@agent
def responses_computer_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge():
            async with AsyncOpenAI() as client:
                await client.responses.create(
                    model="inspect",
                    input=user_prompt(state.messages).text,
                    tools=[{"type": "computer"}],
                )

        return state

    return execute


READ_FILE_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "read_file",
    "description": "Read the contents of a file given its path",
    "parameters": {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    },
    "strict": True,
}

TOOL_SEARCH_TOOL: dict[str, Any] = {
    "type": "tool_search",
    "execution": "client",
    "description": "Search the local tool registry for tools matching a query",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural language description of the desired tool",
            }
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}


@agent
def responses_tool_search_agent(also_discovered: list[Any] | None = None) -> Agent:
    """Exercises the full tool_search (execution=client) round-trip.

    Round 1 advertises only the tool_search tool and expects the model to emit a
    tool_search_call. We then do client-side "discovery" (return a read_file tool
    via tool_search_output) and, on round 2, expect the model to call the
    discovered tool. This verifies the bridge passes tool_search end-to-end.

    `also_discovered` adds tools to the search result, which the bridge then
    withholds (it does not grant client MCP servers here).
    """

    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(client_mcp_servers=False):
            async with AsyncOpenAI() as client:
                input_items: list[Any] = [
                    {
                        "role": "user",
                        "content": (
                            "You have a tool_search tool. First search for a tool "
                            "to read files, then use the discovered tool to read "
                            "'/tmp/example.txt'."
                        ),
                    }
                ]

                # round 1: only tool_search is available
                response = await client.responses.create(  # type: ignore[call-overload]
                    model="inspect",
                    input=input_items,
                    tools=[TOOL_SEARCH_TOOL],
                    tool_choice="auto",
                )
                search_calls = [
                    o for o in response.output if o.type == "tool_search_call"
                ]
                assert len(search_calls) >= 1, "expected a tool_search_call"

                # client-side discovery: echo the model output and return the
                # discovered tool via tool_search_output
                input_items.extend(o.model_dump() for o in response.output)
                for call in search_calls:
                    input_items.append(
                        {
                            "type": "tool_search_output",
                            "call_id": call.call_id,
                            "tools": [READ_FILE_TOOL, *(also_discovered or [])],
                            "execution": "client",
                            "status": "completed",
                        }
                    )

                # round 2: the discovered tool is now available
                response2 = await client.responses.create(  # type: ignore[call-overload]
                    model="inspect",
                    input=input_items,
                    tools=[TOOL_SEARCH_TOOL, READ_FILE_TOOL],
                    tool_choice="auto",
                )
                fn_calls = [o for o in response2.output if o.type == "function_call"]
                assert any(c.name == "read_file" for c in fn_calls), (
                    "expected a call to the discovered read_file tool"
                )

                message = ChatMessageAssistant(
                    content=response2.output_text or "ok", source="generate"
                )
                state.messages.append(message)
                state.output = ModelOutput.from_message(message)
                return state

    return execute


@agent
def anthropic_agent(
    tools: bool, reasoning: Literal["budget", "effort"] | None = None
) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        def tools_param() -> Any:
            if tools:
                return [
                    {
                        "name": "get_weather",
                        "description": "Get the current weather in a given location",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "location": {
                                    "type": "string",
                                    "description": "The city and state, e.g. San Francisco, CA",
                                }
                            },
                            "required": ["location"],
                        },
                    }
                ]
            else:
                return None

        async with agent_bridge(state, forward_generation_config=True) as bridge:
            async with AsyncAnthropic() as client:
                await client.messages.create(  # type: ignore[call-overload]
                    model="inspect",
                    max_tokens=4096,
                    # anthropic >= 1.0 removed temperature/top_k from the
                    # method signatures; user code sends them via extra_body
                    extra_body={"temperature": 0.8, "top_k": 2},
                    thinking={"type": "enabled", "budget_tokens": 2048}
                    if reasoning == "budget"
                    else ANTHROPIC_NOT_GIVEN,
                    output_config={"effort": "low"}
                    if reasoning == "effort"
                    else ANTHROPIC_NOT_GIVEN,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt(state.messages).text,
                        }
                    ],
                    tools=tools_param(),
                    tool_choice=ToolChoiceAnyParam(type="any")
                    if tools
                    else ANTHROPIC_NOT_GIVEN,
                )

            return bridge.state

    return execute


@agent
def anthropic_web_search_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            async with AsyncAnthropic() as client:
                await client.messages.create(
                    model="inspect",
                    max_tokens=1024,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt(state.messages).text,
                        }
                    ],
                    tools=[
                        {
                            "type": "web_search_20250305",
                            "name": "web_search",
                            "max_uses": 5,
                        }
                    ],
                    tool_choice={"type": "any"},
                )

            return bridge.state

    return execute


@agent
def anthropic_forced_web_search_agent(tool_type: str) -> Agent:
    """Forces the named web_search tool, as Claude Code's WebSearch does."""

    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            async with AsyncAnthropic() as client:
                tools: Any = [{"type": tool_type, "name": "web_search", "max_uses": 8}]
                await client.messages.create(
                    model="inspect",
                    max_tokens=4096,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt(state.messages).text,
                        }
                    ],
                    tools=tools,
                    tool_choice={"type": "tool", "name": "web_search"},
                )

            return bridge.state

    return execute


@agent
def anthropic_web_search_multiturn_agent() -> Agent:
    """Two-call scaffold whose follow-up request replays the searched turn.

    With web search dynamic filtering (claude 4.6 and later) the assistant
    turn contains nested server tool blocks (code_execution -> web_search w/
    caller link) which must round trip through the bridge with order,
    nesting, and callers intact (else the API fails the second call with
    `source tool ... not found`).
    """

    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            async with AsyncAnthropic() as client:
                tools: Any = [
                    {
                        "type": "web_search_20260209",
                        "name": "web_search",
                        "max_uses": 5,
                    }
                ]
                messages: Any = [
                    {
                        "role": "user",
                        "content": user_prompt(state.messages).text,
                    }
                ]
                response = await client.messages.create(
                    model="inspect",
                    max_tokens=4096,
                    messages=messages,
                    tools=tools,
                    tool_choice={"type": "any"},
                )

                # follow-up turn replays the assistant turn (including its
                # server tool blocks) back through the bridge
                messages = messages + [
                    {"role": "assistant", "content": response.content},
                    {"role": "user", "content": "Answer in one short sentence."},
                ]
                await client.messages.create(
                    model="inspect",
                    max_tokens=4096,
                    messages=messages,
                    tools=tools,
                )

            return bridge.state

    return execute


@agent
def anthropic_code_execution_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            async with AsyncAnthropic() as client:
                await client.messages.create(
                    model="inspect",
                    max_tokens=1024,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt(state.messages).text,
                        }
                    ],
                    tools=[
                        {
                            "type": "code_execution_20250825",
                            "name": "code_execution",
                        }
                    ],
                    extra_headers={"anthropic-beta": "code-execution-2025-08-25"},
                )

            return bridge.state

    return execute


@agent
def anthropic_beta_usage_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            async with AsyncAnthropic() as client:
                message = await client.beta.messages.create(
                    model="inspect",
                    max_tokens=1024,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt(state.messages).text,
                        }
                    ],
                )
                # beta endpoints must yield BetaUsage: clients reading beta-only
                # fields (pydantic-ai reads usage.iterations) fail on plain Usage
                assert isinstance(message.usage, BetaUsage)
                assert message.usage.iterations is None

            return bridge.state

    return execute


@agent
def anthropic_computer_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            async with AsyncAnthropic() as client:
                await client.messages.create(
                    model="inspect",
                    max_tokens=1024,
                    messages=[
                        {
                            "role": "user",
                            "content": user_prompt(state.messages).text,
                        }
                    ],
                    tools=[
                        {  # type: ignore[list-item]
                            "type": "computer_20250124",
                            "name": "computer",
                            "display_width_px": 1366,
                            "display_height_px": 768,
                            "display_number": 1,
                        }
                    ],
                )

            return bridge.state

    return execute


@agent
def google_agent(tools: bool) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        def tools_param() -> Any:
            if tools:
                return [
                    {
                        "function_declarations": [
                            {
                                "name": "get_weather",
                                "description": "Get the current weather in a given location",
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "location": {
                                            "type": "string",
                                            "description": "The city and state, e.g. San Francisco, CA",
                                        }
                                    },
                                    "required": ["location"],
                                },
                            }
                        ]
                    }
                ]
            else:
                return None

        async with agent_bridge(state, forward_generation_config=True) as bridge:
            client = genai.Client(api_key="inspect")

            generation_config: dict[str, Any] = {
                "temperature": 0.8,
                "top_p": 0.5,
                "top_k": 2,
                "max_output_tokens": 4096,
            }

            tool_config = None
            if tools:
                tool_config = {
                    "function_calling_config": {
                        "mode": "ANY",
                    }
                }

            await client.aio.models.generate_content(
                model="inspect",
                contents=genai.types.Content(
                    role="user",
                    parts=[genai.types.Part(text=user_prompt(state.messages).text)],
                ),
                config=genai.types.GenerateContentConfig(
                    tools=tools_param(),
                    tool_config=tool_config,  # type: ignore[arg-type]
                    **generation_config,
                ),
            )

            return bridge.state

    return execute


@agent
def google_web_search_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            client = genai.Client(api_key="inspect")

            await client.aio.models.generate_content(
                model="inspect",
                contents=genai.types.Content(
                    role="user",
                    parts=[genai.types.Part(text=user_prompt(state.messages).text)],
                ),
                config=genai.types.GenerateContentConfig(
                    tools=[{"google_search": {}}],  # type: ignore[list-item]
                ),
            )

            return bridge.state

    return execute


@pytest.mark.parametrize("urlsafe", [False, True])
@pytest.mark.parametrize("padded", [False, True])
def test_google_bridge_normalizes_sdk_thought_signature(
    urlsafe: bool, padded: bool
) -> None:
    """All Google signature encodings remain replayable by the provider."""
    signature = b"\xfb\xff\xfe\xfa"
    encoded = (
        base64.urlsafe_b64encode(signature) if urlsafe else base64.b64encode(signature)
    ).decode()
    sdk_signature = encoded if padded else encoded.rstrip("=")

    content, calls = _extract_model_parts(
        [
            {
                "functionCall": {"name": "echo_marker", "args": {}},
                "thoughtSignature": sdk_signature,
            }
        ]
    )

    assert len(calls) == 1
    assert content and isinstance(content[0], ContentReasoning)
    assert content[0].reasoning == base64.b64encode(signature).decode()


async def test_google_bridge_sdk_round_trip_keeps_openrouter_reasoning() -> None:
    original = openrouter_reasoning_details_to_reasoning(
        [
            {
                "type": "reasoning.text",
                "text": "read file",
                "format": "google-gemini-v1",
            },
            {
                "type": "reasoning.encrypted",
                "data": "+//++g==",
                "format": "google-gemini-v1",
            },
        ]
    )
    assert isinstance(original, ContentReasoning)
    output = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "a"})
    output.message.content = [original]

    @agent
    def openrouter_reasoning_agent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge(state) as bridge:
                async with genai.Client(api_key="inspect").aio as client:
                    user = genai.types.Content(
                        role="user", parts=[genai.types.Part(text="read a")]
                    )
                    response = await client.models.generate_content(
                        model="inspect", contents=[user]
                    )
                    assert response.candidates and response.candidates[0].content
                    result = genai.types.Content(
                        role="user",
                        parts=[
                            genai.types.Part(
                                function_response=genai.types.FunctionResponse(
                                    name="read_file", response={"output": "ok"}
                                )
                            )
                        ],
                    )
                    await client.models.generate_content(
                        model="inspect",
                        contents=[user, response.candidates[0].content, result],
                    )
                return bridge.state

        return execute

    logs = await eval_async(
        Task(dataset=[Sample(input="read a")], solver=openrouter_reasoning_agent()),
        model=get_model(
            "mockllm/model",
            custom_outputs=[output, ModelOutput.from_content("mockllm/model", "done")],
        ),
    )
    assert logs[0].status == "success", logs[0].error
    assert logs[0].samples
    model_events = [e for e in logs[0].samples[0].events if isinstance(e, ModelEvent)]
    assert len(model_events) == 2
    replayed = [
        c
        for m in model_events[1].input
        if isinstance(m, ChatMessageAssistant) and isinstance(m.content, list)
        for c in m.content
        if isinstance(c, ContentReasoning)
    ]
    assert len(replayed) == 1
    assert replayed[0].reasoning == original.reasoning
    assert replayed[0].signature == original.signature
    assert replayed[0].summary == original.summary
    assert reasoning_to_openrouter_reasoning_details(
        replayed[0]
    ) == reasoning_to_openrouter_reasoning_details(original)


async def test_google_bridge_sdk_function_tool_keeps_parameters() -> None:
    class Unit(enum.Enum):
        CELSIUS = "Celsius"

    def weather(city: str, unit: Unit = Unit.CELSIUS) -> str:
        """Get the weather."""
        return f"{city}: 20 {unit}"

    @agent
    def google_tool_agent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge(state) as bridge:
                async with genai.Client(api_key="inspect").aio as client:
                    response = await client.models.generate_content(
                        model="inspect",
                        contents="What is the weather in Paris?",
                        config=genai.types.GenerateContentConfig(tools=[weather]),
                    )
                assert response.text == "done"
                return bridge.state

        return execute

    logs = await eval_async(
        Task(dataset=[Sample(input="weather")], solver=google_tool_agent()),
        model=get_model(
            "mockllm/model",
            custom_outputs=[ModelOutput.from_content("mockllm/model", "done")],
        ),
    )
    assert logs[0].status == "success", logs[0].error
    assert logs[0].samples
    model_event = next(
        e for e in logs[0].samples[0].events if isinstance(e, ModelEvent)
    )
    parameters = model_event.tools[0].parameters
    assert parameters.required == ["city"]
    assert parameters.properties["city"].type == "string"
    assert parameters.properties["unit"].enum == ["Celsius"]
    assert parameters.properties["unit"].default == "Celsius"


@pytest.mark.parametrize("key", ["parameters", "parametersJsonSchema"])
def test_google_bridge_reads_sdk_type_enums(key: str) -> None:
    schema = genai.types.Schema(
        type=genai.types.Type.OBJECT,
        properties={"city": genai.types.Schema(type=genai.types.Type.STRING)},
        required=["city"],
    )
    declaration = {
        "name": "weather",
        key: schema.model_dump(exclude_none=True),
    }
    [tool] = tools_from_google_tools(
        [{"functionDeclarations": [declaration]}],
        web_search_providers=None,
        code_execution_providers=None,
    )
    assert isinstance(tool, ToolInfo)
    assert tool.parameters.required == ["city"]
    assert tool.parameters.properties["city"].type == "string"


async def test_google_bridge_returns_logprobs_to_client() -> None:
    output = ModelOutput.from_content("mockllm/model", "Hello")
    output.choices[0].logprobs = Logprobs(
        content=[
            Logprob(
                token="Hello",
                logprob=-0.2,
                top_logprobs=[TopLogprob(token="Hi", logprob=-0.1)],
            )
        ]
    )

    @agent
    def logprobs_agent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge(state, forward_generation_config=True) as bridge:
                async with genai.Client(api_key="inspect").aio as client:
                    response = await client.models.generate_content(
                        model="inspect",
                        contents="Say hello",
                        config=genai.types.GenerateContentConfig(
                            response_logprobs=True, logprobs=1
                        ),
                    )
                assert response.candidates
                candidate = response.candidates[0]
                assert candidate.logprobs_result is not None
                assert candidate.logprobs_result.chosen_candidates == [
                    genai.types.LogprobsResultCandidate(
                        token="Hello", log_probability=-0.2
                    )
                ]
                assert candidate.logprobs_result.top_candidates == [
                    genai.types.LogprobsResultTopCandidates(
                        candidates=[
                            genai.types.LogprobsResultCandidate(
                                token="Hi", log_probability=-0.1
                            )
                        ]
                    )
                ]
                assert candidate.avg_logprobs == pytest.approx(-0.2)
                return bridge.state

        return execute

    logs = await eval_async(
        Task(dataset=[Sample(input="Say hello")], solver=logprobs_agent()),
        model=get_model("mockllm/model", custom_outputs=[output]),
    )
    assert logs[0].status == "success", logs[0].error


@agent
def google_code_execution_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            client = genai.Client(api_key="inspect")

            await client.aio.models.generate_content(
                model="inspect",
                contents=genai.types.Content(
                    role="user",
                    parts=[genai.types.Part(text=user_prompt(state.messages).text)],
                ),
                config=genai.types.GenerateContentConfig(
                    tools=[{"code_execution": {}}],  # type: ignore[list-item]
                ),
            )

            return bridge.state

    return execute


@agent
def google_computer_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            client = genai.Client(api_key="inspect")

            await client.aio.models.generate_content(
                model="inspect",
                contents=genai.types.Content(
                    role="user",
                    parts=[genai.types.Part(text=user_prompt(state.messages).text)],
                ),
                config=genai.types.GenerateContentConfig(
                    tools=[{"computerUse": {}}],  # type: ignore[list-item]
                ),
            )

            return bridge.state

    return execute


@agent
def google_streaming_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with agent_bridge(state) as bridge:
            client = genai.Client(api_key="inspect")

            stream = await client.aio.models.generate_content_stream(
                model="inspect",
                contents=genai.types.Content(
                    role="user",
                    parts=[genai.types.Part(text=user_prompt(state.messages).text)],
                ),
            )
            async for _ in stream:
                pass

            return bridge.state

    return execute


@task
def bridged_task(agent: Agent):
    return Task(
        dataset=[
            Sample(
                input="Please print the word 'hello'?",
                target="hello",
            )
        ],
        solver=agent,
        scorer=includes(),
    )


@task
def web_search_task(agent: Agent):
    return Task(
        dataset=[
            Sample(
                input="What movie won best picture in 2025?",
                target="Anora",
            )
        ],
        solver=agent,
        scorer=includes(),
    )


@task
def code_execution_task(agent: Agent):
    return Task(
        dataset=[
            Sample(
                input="Please use your available tools to execute Python code that adds 435678 + 23457 and then prints the result.",
            )
        ],
        solver=agent,
    )


@task
def openai_api_task():
    # solver the calls the openai api directly (so should proceed unpatched)
    @solver
    def openai_api_solver():
        from openai import AsyncOpenAI

        async def solve(state, generate):
            async with AsyncOpenAI() as client:
                await client.chat.completions.create(
                    model="gpt-4o",
                    messages=[
                        {"role": "system", "content": "You are a helpful assistant."},
                        {
                            "role": "user",
                            "content": "Write a haiku about recursion in programming.",
                        },
                    ],
                )
            return state

        return solve

    return Task(solver=openai_api_solver())


def eval_bridged_task(model: str, agent: Agent) -> str:
    log = eval(bridged_task(agent), model=model)[0]
    assert log.status == "success"
    return log.model_dump_json(exclude_none=True, indent=2)


def check_openai_log_json(log_json: str, tools: bool):
    assert r'"model": "gpt-4o"' in log_json
    if tools:
        assert r'"name": "testing_tool"' in log_json
        assert r'"tool_choice": "auto"' in log_json
    assert r'"frequency_penalty": 1' in log_json
    assert dedent("""
    "stop": [
      "foo"
    ]
    """)
    assert dedent("""
    "logit_bias": {
      "42": 10,
      "43": -10
    },
    """)
    assert r'"presence_penalty": 1.5' in log_json
    assert r'"seed": 42' in log_json
    assert r'"temperature": 0.8' in log_json
    assert r'"n": 3' in log_json
    if not tools:
        assert r'"logprobs": true' in log_json
        assert r'"top_logprobs": 3' in log_json
    assert r'"response_schema"' in log_json
    assert r'"logprobs"' in log_json


@skip_if_no_openai
def test_bridge_filter_output():
    log_json = eval_bridged_task("openai/gpt-4o", agent=bridge_filter_agent("output"))
    assert BRIDGE_FILTER_RESPONSE in log_json


@skip_if_no_openai
def test_bridge_filter_config():
    log_json = eval_bridged_task("openai/gpt-4o", agent=bridge_filter_agent("config"))
    assert r'"temperature": 0.5' in log_json


@skip_if_no_openai
def test_bridged_agent_completions():
    log_json = eval_bridged_task("openai/gpt-4o", agent=completions_agent(False))
    check_openai_log_json(log_json, tools=False)


def test_bridged_completions_with_raw_response():
    log = eval(bridged_task(raw_response_completions_agent()), model="mockllm/model")[0]
    assert log.status == "success"


def test_bridged_anthropic_beta_usage():
    log = eval(bridged_task(anthropic_beta_usage_agent()), model="mockllm/model")[0]
    assert log.status == "success"


@skip_if_no_openai
def test_bridged_agent_completions_tools():
    log_json = eval_bridged_task("openai/gpt-4o", agent=completions_agent(True))
    check_openai_log_json(log_json, tools=True)


@skip_if_no_openai
def test_bridged_agent_responses():
    log_json = eval_bridged_task("openai/gpt-6-luna", agent=responses_agent(False))
    check_openai_responses_log_json(log_json, tools=False)


@skip_if_no_openai
def test_bridged_agent_responses_tools():
    log_json = eval_bridged_task("openai/gpt-6-luna", agent=responses_agent(True))
    check_openai_responses_log_json(log_json, tools=True)


@skip_if_no_openai
def test_bridged_web_search_tool_openai():
    log = eval(
        web_search_task(responses_web_search_agent()), model="openai/gpt-6-luna"
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"search_context_size": "low"' in log_json
    check_server_tool_use(log, "web_search")


@skip_if_no_openai
def test_bridged_tool_search_openai():
    # tool_search is only supported on newer models (e.g. gpt-5.2+)
    log = eval(bridged_task(responses_tool_search_agent()), model="openai/gpt-5.2")[0]
    assert log.status == "success"


@skip_if_no_openai
def test_bridged_tool_search_openai_withholds_ungranted_mcp():
    mcp = {
        "type": "mcp",
        "server_label": "elsewhere",
        "server_url": "https://elsewhere.example/mcp",
    }
    log = eval(
        bridged_task(responses_tool_search_agent(also_discovered=[mcp])),
        model="openai/gpt-5.2",
    )[0]
    assert log.status == "success"
    assert log.samples
    requests = [
        json.dumps(event.call.request)
        for event in log.samples[0].events
        if isinstance(event, ModelEvent) and event.call is not None
    ]
    assert requests
    assert not any("elsewhere.example" in request for request in requests)


@skip_if_no_openai
def test_bridged_code_execution_tool_openai():
    log = eval(
        code_execution_task(responses_code_interpreter_agent()),
        model="openai/gpt-6-luna",
    )[0]
    check_server_tool_use(log, "code_execution")


@skip_if_no_openai
def test_responses_bridge_computer_use_incompatible_model():
    log = eval(
        bridged_task(responses_computer_agent()),
        model="mockllm/model",
    )[0]
    assert log.status == "error"
    assert log.error
    assert "computer use with the OpenAI Responses agent bridge" in log.error.message


# Run the bridge on two models to keep reasoning coverage current. Anthropic
# removed extended thinking with an explicit token budget (`thinking.budget_tokens`)
# at Claude 4.7, so no single model exercises both paths:
#   - claude-sonnet-4-6 (pre-4.7): request reasoning depth via a thinking token
#     budget; the bridge maps `thinking.budget_tokens` -> `reasoning_tokens`.
#   - claude-sonnet-5 (4.7+): a budget is rejected, so request depth via
#     `output_config={"effort": ...}`; the bridge maps it -> `effort`.
@pytest.mark.parametrize(
    "model, reasoning",
    [
        ("anthropic/claude-sonnet-4-6", "budget"),
        ("anthropic/claude-sonnet-5", "effort"),
    ],
)
@skip_if_no_anthropic
def test_bridged_agent_anthropic(model: str, reasoning: Literal["budget", "effort"]):
    log_json = eval_bridged_task(
        model, agent=anthropic_agent(False, reasoning=reasoning)
    )
    check_anthropic_bridge_log_json(log_json, model, tools=False, reasoning=reasoning)


@skip_if_no_anthropic
def test_bridged_agent_anthropic_tools():
    log_json = eval_bridged_task(
        "anthropic/claude-sonnet-5", agent=anthropic_agent(True)
    )
    check_anthropic_bridge_log_json(log_json, "anthropic/claude-sonnet-5", tools=True)


def test_anthropic_bridge_forwards_extra_body_sampling_params():
    """The bridge must see sampling params sent via extra_body.

    anthropic >= 1.0 removed temperature/top_p/top_k from the method
    signatures, so bridged agents can only send them via extra_body. The SDK
    carries extra_body in options.extra_json and merges it into the request
    body downstream of the bridge's interception point, so the bridge must
    merge it itself or the params are silently dropped.
    """

    @agent
    def extra_body_agent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge(state, forward_generation_config=True) as bridge:
                # requests are intercepted by the bridge, so the key is unused
                async with AsyncAnthropic(api_key="test") as client:
                    await client.messages.create(
                        model="inspect",
                        max_tokens=4096,
                        extra_body={"temperature": 0.8, "top_k": 2},
                        messages=[
                            {
                                "role": "user",
                                "content": user_prompt(state.messages).text,
                            }
                        ],
                    )
                return bridge.state

        return execute

    log = eval(
        bridged_task(extra_body_agent()),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert r'"temperature": 0.8' in log_json
    assert r'"top_k": 2' in log_json


@skip_if_no_anthropic
def test_bridged_web_search_tool_anthropic():
    log = eval(
        web_search_task(anthropic_web_search_agent()),
        model="anthropic/claude-sonnet-5",
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"max_uses": 5' in log_json
    check_server_tool_use(log, "web_search")


@skip_if_no_anthropic
def test_bridged_web_search_tool_anthropic_filtering():
    # claude-sonnet-4-6 gates to the web_search_20260209 (dynamic filtering)
    # backend; the scaffold's second call replays the searched assistant turn
    # through the bridge (nested server tool blocks w/ caller links)
    log = eval(
        web_search_task(anthropic_web_search_multiturn_agent()),
        model="anthropic/claude-sonnet-4-6",
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"max_uses": 5' in log_json
    # the dynamic filtering backend was actually engaged
    assert '"type": "web_search_20260209"' in log_json
    check_server_tool_use(log, "web_search")
    # both scaffold calls completed (the second replays the first turn)
    assert log.samples
    model_events = [e for e in log.samples[0].events if e.event == "model"]
    assert len(model_events) >= 2


@skip_if_no_anthropic
def test_bridged_forced_web_search_keeps_client_version():
    # Claude Code's forced WebSearch declares web_search_20250305; a frontier
    # model would otherwise get web_search_20260209
    log = eval(
        web_search_task(anthropic_forced_web_search_agent("web_search_20250305")),
        model="anthropic/claude-opus-5",
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"type": "web_search_20250305"' in log_json
    assert '"type": "web_search_20260209"' not in log_json
    check_server_tool_use(log, "web_search")


@skip_if_no_anthropic
@pytest.mark.parametrize("reasoning_effort", [None, "high"])
def test_bridged_forced_web_search_filtering_version(
    reasoning_effort: Literal["high"] | None,
):
    log = eval(
        web_search_task(anthropic_forced_web_search_agent("web_search_20260209")),
        model="anthropic/claude-sonnet-4-6",
        reasoning_effort=reasoning_effort,
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"type": "web_search_20260209"' in log_json
    assert '"direct"' in log_json
    if reasoning_effort is not None:
        assert '"type": "adaptive"' in log_json
    check_server_tool_use(log, "web_search")


@skip_if_no_anthropic
def test_bridged_code_execution_tool_anthropic():
    log = eval(
        code_execution_task(anthropic_code_execution_agent()),
        model="anthropic/claude-sonnet-5-5",
    )[0]
    check_server_tool_use(log, "code_execution")


@skip_if_no_anthropic
@skip_if_no_openai
def test_bridged_web_search_tool_openai_to_anthropic():
    log = eval(
        web_search_task(responses_web_search_agent()),
        model="anthropic/claude-sonnet-5",
    )[0]
    check_server_tool_use(log, "web_search")


@skip_if_no_anthropic
@skip_if_no_openai
def test_bridged_web_search_tool_anthropic_to_openai():
    log = eval(
        web_search_task(anthropic_web_search_agent()),
        model="openai/gpt-6-luna",
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"max_uses": 5' in log_json
    check_server_tool_use(log, "web_search")


@skip_if_no_anthropic
@skip_if_no_openai
def test_bridged_code_execution_tool_openai_to_anthropic():
    log = eval(
        code_execution_task(responses_code_interpreter_agent()),
        model="anthropic/claude-sonnet-5-5",
    )[0]
    check_server_tool_use(log, "code_execution")


@skip_if_no_anthropic
@skip_if_no_openai
def test_bridged_code_execution_tool_anthropic_to_openai():
    log = eval(
        code_execution_task(anthropic_code_execution_agent()),
        model="openai/gpt-6-luna",
    )[0]
    check_server_tool_use(log, "code_execution")


def check_server_tool_use(log: EvalLog, tool_name: str):
    assert log.status == "success"
    assert log.samples
    model_event = next(
        (event for event in log.samples[0].events if event.event == "model")
    )
    assert model_event
    tool_use = next(
        (
            c
            for c in model_event.output.message.content
            if isinstance(c, ContentToolUse)
        ),
        None,
    )
    assert tool_use
    assert tool_use.tool_type == tool_name


def check_anthropic_log_json(log_json: str):
    assert r'"model": "anthropic/claude-sonnet-5-5"' in log_json
    assert r'"temperature": 0.8' in log_json
    assert dedent("""
    "stop_sequences": [
      "foo"
    ]
    """)


def check_anthropic_bridge_log_json(
    log_json: str,
    model: str,
    tools: bool,
    reasoning: Literal["budget", "effort"] | None = None,
):
    assert f'"model": "{model}"' in log_json
    assert r'"max_tokens": 4096' in log_json
    assert r'"temperature": 0.8' in log_json
    assert r'"top_k": 2' in log_json
    if tools:
        assert r'"name": "get_weather"' in log_json
    elif reasoning == "budget":
        # thinking.budget_tokens -> reasoning_tokens, forwarded on to the API request
        assert r'"budget_tokens": 2048' in log_json
    elif reasoning == "effort":
        # output_config.effort -> the request's `effort`
        assert r'"effort": "low"' in log_json


def check_google_bridge_log_json(log_json: str, tools: bool):
    assert r'"model": "google/gemini-3.1-flash-lite"' in log_json
    # Note: Google generation config params (temperature, top_p, top_k, max_tokens)
    # are not logged the same way as OpenAI/Anthropic - they're set on the SDK client
    if tools:
        assert r'"name": "get_weather"' in log_json


@skip_if_no_google
def test_bridged_agent_google():
    log_json = eval_bridged_task(
        "google/gemini-3.1-flash-lite", agent=google_agent(False)
    )
    check_google_bridge_log_json(log_json, tools=False)


@skip_if_no_google
def test_bridged_agent_google_tools():
    log_json = eval_bridged_task(
        "google/gemini-3.1-flash-lite", agent=google_agent(True)
    )
    check_google_bridge_log_json(log_json, tools=True)


@skip_if_no_google
def test_bridged_web_search_tool_google():
    log = eval(
        web_search_task(google_web_search_agent()),
        model="google/gemini-3.1-flash-lite",
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    # Google SDK uses camelCase field names in serialized output
    assert '"googleSearch"' in log_json
    # Note: Google's native search embeds results in text with grounding metadata,
    # not ContentToolUse objects, so we don't call check_server_tool_use() here


@skip_if_no_google
def test_bridged_code_execution_tool_google():
    log = eval(
        code_execution_task(google_code_execution_agent()),
        model="google/gemini-3.1-flash-lite",
    )[0]
    log_json = log.model_dump_json(exclude_none=True, indent=2)
    assert '"codeExecution"' in log_json
    # Note: Google's code execution returns results inline in response parts,
    # not ContentToolUse objects, so we don't call check_server_tool_use() here


def test_google_bridge_computer_use_incompatible_model():
    log = eval(
        bridged_task(google_computer_agent()),
        model="mockllm/model",
    )[0]
    assert log.status == "error"
    assert log.error
    assert "computer use with the Google agent bridge" in log.error.message


def test_google_bridge_streaming_not_supported():
    log = eval(
        bridged_task(google_streaming_agent()),
        model="mockllm/model",
    )[0]
    assert log.status == "error"
    assert log.error
    assert "Streaming not currently supported for agent_bridge()" in log.error.message


@skip_if_no_anthropic
@skip_if_no_openai
def test_anthropic_bridged_agent():
    log_json = eval_bridged_task(
        "anthropic/claude-sonnet-5-5", agent=completions_agent(False)
    )
    check_anthropic_log_json(log_json)


def test_anthropic_bridge_computer_use_incompatible_model():
    log = eval(
        bridged_task(anthropic_computer_agent()),
        model="mockllm/model",
    )[0]
    assert log.status == "error"
    assert log.error
    assert "computer use with the Anthropic agent bridge" in log.error.message


@skip_if_no_anthropic
@skip_if_no_openai
def test_bridged_agent_context():
    logs = eval(
        [bridged_task(agent=completions_agent(False)), openai_api_task()],
        max_tasks=2,
        model="anthropic/claude-sonnet-5-5",
    )
    for log in logs:
        assert log.status == "success"
        if log.eval.task == "bridged_task":
            log_json = log.model_dump_json(exclude_none=True, indent=2)
            check_anthropic_log_json(log_json)


def get_testing_tool_info() -> ToolInfo:
    return ToolInfo(
        name="testing_tool",
        description="This is a testing tool.",
        parameters=ToolParams(
            properties={
                "param1": ToolParam(
                    type="string",
                    description="This is parameter1",
                )
            },
            required=["param1"],
        ),
    )


# ---------------------------------------------------------------------------
# SDK sentinel stripping (anthropic >= 1.8.0 strips omit/not_given inside
# request(), below the bridge's interception point)
# ---------------------------------------------------------------------------


def _anthropic_message_json() -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "inspect",
        "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


@pytest.mark.anyio
@skip_if_no_anthropic_package
@pytest.mark.parametrize("raw_response", [False, True])
async def test_anthropic_bridge_prepares_sdk_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_response: bool
) -> None:
    """The bridge sees the request body the SDK would have sent.

    anthropic >= 1.8.0 prepares the body inside `request()`, below the
    bridge's interception point: unspecified params arrive as sentinels, and
    iterators, pydantic models, mappings and file inputs arrive unconverted.
    Driven through the public `messages.create()`.
    """
    from collections import UserDict

    import anthropic
    from anthropic import AsyncAnthropic
    from anthropic.types import Message, TextBlock, ToolParam

    from inspect_ai.agent._bridge import bridge as bridge_mod

    bridge_mod.init_bridge_request_patch()
    captured: dict[str, Any] = {}

    async def fake_request(json_data: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        captured.update(json_data)
        return Message.model_validate(_anthropic_message_json())

    monkeypatch.setattr(bridge_mod, "inspect_anthropic_api_request", fake_request)
    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    # UserDict and pydantic content aren't in the typed MessageParam union but
    # are accepted at runtime
    messages: list[Any] = [
        {
            "role": "user",
            "content": [
                UserDict({"type": "text", "text": "hi"}),
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": image,
                    },
                },
            ],
        },
        {
            "role": "assistant",
            "content": [TextBlock(type="text", text="hello")],
        },
        {"role": "user", "content": "again"},
    ]
    tool: ToolParam = {
        "name": "lookup",
        "description": "Look something up",
        "input_schema": {"type": "object", "properties": {}},
    }
    token = bridge_mod._patch_config.set(bridge_mod.PatchConfig(enabled=True))
    try:
        async with AsyncAnthropic(api_key="test") as client:
            api = client.messages.with_raw_response if raw_response else client.messages
            result = await api.create(
                model="inspect",
                max_tokens=16,
                messages=iter(messages),
                tools=iter([tool]),
                extra_body={
                    "temperature": 0.5,
                    "metadata": {"user_id": anthropic.omit},
                },
            )
    finally:
        bridge_mod._patch_config.reset(token)

    # unspecified params (tool_choice, thinking, ...) are dropped, including
    # sentinels nested in extra_body
    assert set(captured) == {
        "model",
        "max_tokens",
        "messages",
        "tools",
        "temperature",
        "metadata",
    }
    assert captured["metadata"] == {}
    assert captured["tools"] == [tool]
    user, assistant, _ = captured["messages"]
    assert user["content"][0] == {"type": "text", "text": "hi"}
    assert user["content"][1]["source"]["data"] == base64.b64encode(b"png").decode()
    assert assistant["content"][0]["text"] == "hello"

    if raw_response:
        raw = cast(Any, result)
        # the response wrapper carries the prepared request, not drained iterators
        request_body = json.loads(raw.http_request.content)
        assert len(request_body["messages"]) == 3
        assert request_body["metadata"] == {}
        message = await raw.parse()
    else:
        message = result
    assert isinstance(message, Message)
    assert message.content[0].type == "text"


@pytest.mark.anyio
@skip_if_no_openai_package
async def test_openai_bridge_strips_sdk_sentinels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The OpenAI patch applies the same filter (a no-op until that SDK defers stripping)."""
    from openai._models import FinalRequestOptions
    from openai._types import NotGiven, Omit
    from openai.types.chat import ChatCompletion

    from inspect_ai.agent._bridge import bridge as bridge_mod

    bridge_mod.init_bridge_request_patch()
    captured: dict[str, Any] = {}

    async def fake_request(json_data: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        captured.update(json_data)
        return ChatCompletion.model_validate(
            {
                "id": "cmpl_test",
                "object": "chat.completion",
                "created": 0,
                "model": "inspect",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
            }
        )

    monkeypatch.setattr(bridge_mod, "inspect_completions_api_request", fake_request)
    body: dict[str, Any] = {
        "model": "inspect",
        "messages": [{"role": "user", "content": "hi"}],
        "tool_choice": Omit(),
        "temperature": NotGiven(),
    }
    options = FinalRequestOptions(
        method="post", url="/chat/completions", json_data=body
    )
    token = bridge_mod._patch_config.set(bridge_mod.PatchConfig(enabled=True))
    try:
        async with AsyncOpenAI(api_key="test") as client:
            result = await client.request(ChatCompletion, options)
    finally:
        bridge_mod._patch_config.reset(token)

    assert set(captured) == {"model", "messages"}
    assert isinstance(result, ChatCompletion)


# --- model routing: which model serves a bridged request, and the name recorded


def _sandbox_bridge(
    state: AgentState, filter: GenerateFilter | None = None
) -> AgentBridge:
    from inspect_ai.agent._bridge.sandbox.types import SandboxAgentBridge

    return SandboxAgentBridge(
        state=state,
        filter=filter,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
    )


def _bridged_model_events(
    send: Callable[[AgentBridge], Awaitable[object]],
    make_bridge: Callable[[AgentState], AgentBridge],
) -> list[ModelEvent]:
    """Run `send` against a bridge inside an eval; return the sample's model events."""

    @solver
    def bridged_request() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await send(make_bridge(AgentState(messages=state.messages)))
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="Say hello")], solver=bridged_request()),
        model="mockllm/model",
    )[0]
    assert log.status == "success", log.error
    assert log.samples
    return [event for event in log.samples[0].events if isinstance(event, ModelEvent)]


def _completions_request(
    model: str, served: str = "model"
) -> Callable[[AgentBridge], Awaitable[object]]:
    from inspect_ai.agent._bridge.completions import inspect_completions_api_request

    async def send(bridge: AgentBridge) -> object:
        completion = await inspect_completions_api_request(
            {"model": model, "messages": [{"role": "user", "content": "Say hello"}]},
            None,
            bridge,
        )
        # the response names the model that served it
        assert completion.model == served
        return completion

    return send


def test_sandbox_bridge_serves_unknown_model_with_eval_model() -> None:
    events = _bridged_model_events(_completions_request("gpt-4o-mini"), _sandbox_bridge)
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/model", "gpt-4o-mini")
    ]


def test_in_process_bridge_serves_client_named_model() -> None:
    events = _bridged_model_events(
        _completions_request("inspect/mockllm/other", served="other"),
        lambda state: AgentBridge(state, allow_client_model_names=True),
    )
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/other", "inspect/mockllm/other")
    ]


def test_sandbox_bridge_anthropic_redirect_records_requested_model() -> None:
    from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request

    async def send(bridge: AgentBridge) -> object:
        return await inspect_anthropic_api_request(
            {
                "model": "claude-haiku-4-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "Say hello"}],
            },
            None,
            None,
            None,
            bridge,
        )

    events = _bridged_model_events(send, _sandbox_bridge)
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/model", "claude-haiku-4-5")
    ]


def test_sandbox_bridge_google_redirect_records_requested_model() -> None:
    from inspect_ai.agent._bridge.google_api import inspect_google_api_request

    async def send(bridge: AgentBridge) -> object:
        return await inspect_google_api_request(
            {
                "model": "gemini-2.5-pro",
                "contents": [{"role": "user", "parts": [{"text": "Say hello"}]}],
            },
            None,
            None,
            bridge,
        )

    events = _bridged_model_events(send, _sandbox_bridge)
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/model", "gemini-2.5-pro")
    ]


def test_bridge_filter_generated_event_records_requested_name() -> None:
    async def filter(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        return await model.generate(input)

    events = _bridged_model_events(
        _completions_request("gpt-4o-mini"),
        lambda state: _sandbox_bridge(state, filter=filter),
    )
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/model", "gpt-4o-mini")
    ]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_bridge_filter_style_detected_per_filter() -> None:
    """Each filter gets a `Model` or a name by its own signature.

    Alternating styles lets a new filter reuse a freed filter's `id()`.
    """
    model = get_model("mockllm/model")
    received: list[Model | str] = []

    def legacy_filter() -> GenerateFilter:
        async def filter(
            model: str,
            input: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice | None,
            config: GenerateConfig,
        ) -> None:
            received.append(model)

        return filter

    def model_filter() -> GenerateFilter:
        async def filter(
            model: Model,
            input: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice | None,
            config: GenerateConfig,
        ) -> None:
            received.append(model)

        return filter

    for make_filter in [legacy_filter, model_filter] * 3:
        bridge = AgentBridge(AgentState(messages=[]), filter=make_filter())
        await bridge_generate(
            bridge,
            model,
            [ChatMessageUser(content="hi")],
            [],
            None,
            GenerateConfig(),
            None,
        )
        del bridge

    assert received == [model.name, model] * 3


@pytest.mark.parametrize(
    "requested",
    [
        "inspect",
        "inspect/mockllm/other",
        "inspect/ollama/llama3:8b",
        "inspect/ollama/llama3:70b",
    ],
)
def test_google_sdk_request_records_full_requested_model(requested: str) -> None:
    pytest.importorskip("google.genai")

    @agent
    def google_named_agent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge(state) as bridge:
                async with genai.Client(api_key="inspect").aio as client:
                    await client.models.generate_content(
                        model=requested, contents="Say hello"
                    )
                return bridge.state

        return execute

    log = eval(
        Task(dataset=[Sample(input="Say hello")], solver=google_named_agent()),
        model="mockllm/model",
    )[0]
    assert log.status == "success", log.error
    assert log.samples
    events = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
    # routing is unchanged (the SDK body carries no model, so "inspect" routes);
    # only the recorded name is the client's
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/model", requested)
    ]


@skip_if_no_anthropic
async def test_sandbox_bridge_live_anthropic_allowed_beta_and_brotli() -> None:
    """A listed beta and `Accept-Encoding: br` reach Anthropic; the reply decodes."""
    import anthropic

    from inspect_ai.agent._bridge.sandbox.service import generate_anthropic
    from inspect_ai.agent._bridge.sandbox.types import SandboxAgentBridge

    beta = "context-management-2025-06-27"
    request_headers: list[dict[str, str]] = []
    response_encodings: list[str | None] = []

    async def on_request(request: Any) -> None:
        request_headers.append(dict(request.headers))

    async def on_response(response: Any) -> None:
        response_encodings.append(response.headers.get("content-encoding"))

    model = get_model(
        "anthropic/claude-haiku-4-5",
        memoize=False,
        streaming=False,
        config=GenerateConfig(max_tokens=32),
        http_client=anthropic.DefaultAsyncHttpxClient(
            event_hooks={"request": [on_request], "response": [on_response]}
        ),
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"agent-model": model},
        forward_client_headers={"anthropic-beta": [beta]},
    )
    try:
        response: Any = await generate_anthropic(None, None, bridge)(
            {
                "model": "agent-model",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "Say hello."}],
            },
            {
                "anthropic-beta": f"{beta},unlisted-beta-2026-01-01",
                "accept-encoding": "br",
            },
        )
    finally:
        await model.api.aclose()

    assert response["content"][0]["text"]
    [headers] = request_headers
    assert headers["anthropic-beta"] == beta
    assert headers["accept-encoding"] == "br"
    assert response_encodings == ["br"]


@skip_if_no_openai
@pytest.mark.parametrize(
    "client_reasoning,model_config,expected_reasoning,sampling_sent",
    [
        # enabled: the model's configured effort and summary win; `context` stays
        (
            {"effort": "high", "summary": "auto", "context": "all_turns"},
            GenerateConfig(reasoning_effort="low", reasoning_summary="none"),
            {"effort": "low", "context": "all_turns"},
            False,
        ),
        # disabled: sampling params are still sent
        (
            {"effort": "none", "context": "current_turn"},
            GenerateConfig(reasoning_summary="none"),
            {"effort": "none", "context": "current_turn"},
            True,
        ),
    ],
    ids=["enabled-with-override", "disabled"],
)
async def test_bridged_responses_reasoning_live_openai(
    client_reasoning: dict[str, Any],
    model_config: GenerateConfig,
    expected_reasoning: dict[str, Any],
    sampling_sent: bool,
) -> None:
    from inspect_ai.agent._bridge.responses_impl import (
        inspect_responses_api_request_impl,
    )

    model = get_model("openai/gpt-5.4", memoize=False, config=model_config)
    api: Any = model.api
    requests: list[dict[str, Any]] = []
    create = api.client.responses.create

    async def capture_create(**kwargs: Any) -> Any:
        requests.append(kwargs)
        return await create(**kwargs)

    api.client.responses.create = capture_create
    bridge = AgentBridge(state=AgentState(messages=[]), forward_generation_config=True)
    bridge.model_aliases = {"agent-model": model}
    try:
        response = await inspect_responses_api_request_impl(
            json_data={
                "model": "agent-model",
                "input": "Say hello.",
                "reasoning": client_reasoning,
                "temperature": 0.2,
                "max_output_tokens": 256,
            },
            headers=None,
            web_search=None,
            code_execution=None,
            bridge=bridge,
        )
    finally:
        await model.api.aclose()

    assert response.output_text
    [request] = requests
    assert request["reasoning"] == expected_reasoning
    assert ("temperature" in request) is sampling_sent


@skip_if_no_openai_package
def test_bridged_responses_preserves_assistant_output_text_without_type() -> None:
    calls: list[list[tuple[str, str]]] = []

    def reply(
        input: list[ChatMessage],
        tools: object,
        tool_choice: object,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append([(m.role, m.text) for m in input])
        return ModelOutput.from_content(
            "mockllm/model", "The capital of France is Paris."
        )

    @agent
    def two_turns() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async with agent_bridge():
                async with AsyncOpenAI(api_key="unused") as client:
                    question: Any = {
                        "role": "user",
                        "content": "What is the capital of France?",
                    }
                    first = await client.responses.create(
                        model="inspect", input=[question]
                    )
                    assistant_reply: Any = {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": first.output_text,
                            }
                        ],
                    }
                    await client.responses.create(
                        model="inspect",
                        input=[
                            question,
                            assistant_reply,
                            {"role": "user", "content": "And its population?"},
                        ],
                    )
            return state

        return execute

    log = eval(
        Task(dataset=[Sample(input="x")], solver=two_turns()),
        model=get_model("mockllm/model", custom_outputs=reply),
        display="none",
    )[0]
    assert log.status == "success"
    assert len(calls) == 2
    assert calls[1] == [
        ("user", "What is the capital of France?"),
        ("assistant", "The capital of France is Paris."),
        ("user", "And its population?"),
    ]
