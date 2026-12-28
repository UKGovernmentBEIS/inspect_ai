"""Unit tests for bridge generation-parameter forwarding.

These exercise the per-format `generate_config_from_*` extractors together with
`clear_generation_params` (the helper applied when a bridge is configured not to
forward client generation parameters, the default). They are fast and require no
provider SDKs or API keys.
"""

from typing import Any

import pytest
from pydantic import BaseModel

from inspect_ai.agent._bridge._errors import (
    BridgePolicyError,
    provider_error_payload,
)
from inspect_ai.agent._bridge.anthropic_api_impl import generate_config_from_anthropic
from inspect_ai.agent._bridge.completions import (
    generate_config_from_openai_completions,
)
from inspect_ai.agent._bridge.google_api_impl import generate_config_from_google
from inspect_ai.agent._bridge.responses_impl import (
    generate_config_from_openai_responses,
)
from inspect_ai.agent._bridge.util import (
    _GENERATION_PARAM_FIELDS,
    _unmodelled_schema_keywords,
    clear_generation_params,
    client_json_schema,
    validate_client_config,
)
from inspect_ai.model import GenerateConfig, GenerateInput, Model, ModelOutput
from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.tool._tool_choice import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.util._json import json_schema_dump

# generation-tuning fields that must be dropped when not forwarding.
# Hard-coded (not derived from the implementation's list) so this test fails if
# the helper's field list drifts from what we expect to be cleared.
GENERATION_FIELDS = {
    "max_tokens",
    "temperature",
    "top_p",
    "top_k",
    "frequency_penalty",
    "presence_penalty",
    "num_choices",
    "logprobs",
    "top_logprobs",
    "prompt_logprobs",
    "logit_bias",
    "effort",
    "reasoning_effort",
    "reasoning_tokens",
    "reasoning_summary",
    "reasoning_mode",
    "verbosity",
}


def test_generation_param_fields_match_expected():
    # guard against the helper's cleared-field list drifting from this test's
    # expectations in either direction
    assert set(_GENERATION_PARAM_FIELDS) == GENERATION_FIELDS


# structural fields that must always survive clearing
STRUCTURAL_FIELDS = (
    "system_message",
    "stop_seqs",
    "response_schema",
    "parallel_tool_calls",
    "seed",
)


def _assert_cleared(config) -> None:
    for field in GENERATION_FIELDS:
        assert getattr(config, field) is None, f"{field} should be cleared"


def test_openai_completions_forward_then_clear():
    json_data = {
        "model": "inspect",
        "max_tokens": 256,
        "temperature": 0.8,
        "top_p": 0.9,
        "frequency_penalty": 1.0,
        "presence_penalty": 1.5,
        "n": 3,
        "logprobs": True,
        "top_logprobs": 3,
        "logit_bias": {42: 10},
        "reasoning_effort": "low",
        # structural
        "stop": ["foo"],
        "seed": 42,
        "parallel_tool_calls": True,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "message", "schema": {"type": "object"}},
        },
    }

    # raw extraction forwards the generation-tuning params
    config = generate_config_from_openai_completions(json_data)
    assert config.max_tokens == 256
    assert config.temperature == 0.8
    assert config.num_choices == 3
    assert config.logprobs is True
    assert config.reasoning_effort == "low"

    # clearing drops gen-tuning, keeps structural
    clear_generation_params(config)
    _assert_cleared(config)
    assert config.stop_seqs == ["foo"]
    assert config.seed == 42
    assert config.parallel_tool_calls is True
    assert config.response_schema is not None


def test_openai_responses_forward_then_clear():
    json_data = {
        "model": "inspect",
        "instructions": "You are a dope model.",
        "max_output_tokens": 2048,
        "temperature": 0.8,
        "top_p": 0.9,
        "top_logprobs": 3,
        "include": ["message.output_text.logprobs"],
        "reasoning": {"effort": "low", "summary": "auto"},
        # structural
        "parallel_tool_calls": True,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "message",
                "schema": {"type": "object"},
            }
        },
    }

    config = generate_config_from_openai_responses(json_data)
    assert config.max_tokens == 2048
    assert config.temperature == 0.8
    assert config.reasoning_effort == "low"
    assert config.reasoning_summary == "auto"
    assert config.logprobs is True
    assert config.top_logprobs == 3

    clear_generation_params(config)
    _assert_cleared(config)
    assert config.system_message == "You are a dope model."
    assert config.parallel_tool_calls is True
    assert config.response_schema is not None


def test_openai_responses_reasoning_object_maps_to_config() -> None:
    json_data = {
        "model": "inspect",
        "reasoning": {"context": "all_turns", "effort": "max", "summary": "auto"},
    }

    config = generate_config_from_openai_responses(json_data)

    # the bridge attaches the object itself only for Responses requests, after
    # resolving the Inspect config (see test_bridged_reasoning_* below)
    assert config.reasoning_effort == "max"
    assert config.reasoning_summary == "auto"
    assert "reasoning" not in (config.extra_body or {})


def test_openai_responses_reasoning_mode_and_summary_alias_map_to_config() -> None:
    config = generate_config_from_openai_responses(
        {
            "model": "inspect",
            "reasoning": {"mode": "pro", "generate_summary": "detailed"},
        }
    )
    assert config.reasoning_mode == "pro"
    assert config.reasoning_summary == "detailed"

    # `summary` wins over its deprecated alias
    config = generate_config_from_openai_responses(
        {
            "model": "inspect",
            "reasoning": {"summary": "concise", "generate_summary": "detailed"},
        }
    )
    assert config.reasoning_summary == "concise"


def test_responses_requests_detected_from_provider_request_selection() -> None:
    from inspect_ai.agent._bridge.responses_impl import _sends_responses_requests
    from inspect_ai.model._model import get_model
    from inspect_ai.tool import web_search

    def sends(model: str, tools: list[Any] | None = None, **model_args: Any) -> bool:
        return _sends_responses_requests(
            get_model(model, api_key="test-key", memoize=False, **model_args),
            tools or [],
            None,
            GenerateConfig(),
        )

    assert sends("openai/gpt-5.4")
    assert not sends("openai/gpt-4o", responses_api=False)
    # native tools switch an OpenAI chat-completions model to Responses
    assert sends("openai/gpt-4o", [web_search({"openai": True})], responses_api=False)
    assert sends(
        "openai-api/testsvc/gpt-5.4", base_url=_COMPATIBLE_URL, responses_api=True
    )
    assert not sends("openai-api/testsvc/gpt-5.4", base_url=_COMPATIBLE_URL)
    assert not sends(
        "openai-api-completions/testsvc/model",
        base_url=_COMPATIBLE_URL,
        responses_api=True,
    )
    # Perplexity sends every request to the Agent API's Responses endpoint
    assert sends("perplexity/sonar")
    assert not sends("mockllm/model")


_COMPATIBLE_URL = "http://127.0.0.1:9/v1"

_CLIENT_REASONING = {"effort": "low", "summary": "detailed", "context": "all_turns"}


def _mock_responses_response() -> Any:
    from openai.types.responses import (
        Response,
        ResponseOutputMessage,
        ResponseOutputText,
        ResponseUsage,
    )
    from openai.types.responses.response_usage import (
        InputTokensDetails,
        OutputTokensDetails,
    )

    return Response.model_construct(
        id="resp-test",
        created_at=0,
        model="gpt-5.4",
        object="response",
        output=[
            ResponseOutputMessage.model_construct(
                id="msg-1",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText.model_construct(
                        type="output_text", text="ok", annotations=[]
                    )
                ],
            )
        ],
        parallel_tool_calls=True,
        status="completed",
        tool_choice="auto",
        tools=[],
        usage=ResponseUsage.model_construct(
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            input_tokens_details=InputTokensDetails.model_construct(cached_tokens=0),
            output_tokens_details=OutputTokensDetails.model_construct(
                reasoning_tokens=0
            ),
        ),
        error=None,
    )


class _ChatRequestCaptured(Exception):
    pass


def _capturing_model(
    model_name: str = "openai/gpt-5.4", **model_args: Any
) -> tuple[Any, list[dict[str, Any]]]:
    """An OpenAI-protocol model whose provider requests are captured, not sent."""
    from inspect_ai.model._model import get_model

    model = get_model(model_name, api_key="test-key", memoize=False, **model_args)
    api: Any = model.api
    # skip the one-time account probe for reasoning summaries
    api._reasoning_summaries = True
    requests: list[dict[str, Any]] = []

    async def create_response(**kwargs: Any) -> Any:
        requests.append(kwargs)
        return _mock_responses_response()

    async def create_chat_completion(**kwargs: Any) -> Any:
        requests.append(kwargs)
        raise _ChatRequestCaptured()

    api.client.responses.create = create_response
    api.client.chat.completions.create = create_chat_completion
    return model, requests


async def _bridged_responses_request(
    model: Any,
    request: dict[str, Any],
    *,
    forward_generation_config: bool = True,
    web_search: Any = None,
    filter: Any = None,
) -> None:
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.responses_impl import (
        inspect_responses_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge

    bridge = AgentBridge(
        state=AgentState(messages=[]),
        filter=filter,
        forward_generation_config=forward_generation_config,
    )
    bridge.model_aliases = {"agent-model": model}
    await inspect_responses_api_request_impl(
        json_data={
            "model": "agent-model",
            "input": [{"role": "user", "content": "hi"}],
            **request,
        },
        headers=None,
        web_search=web_search,
        code_execution=None,
        bridge=bridge,
    )


@pytest.mark.anyio
async def test_bridged_reasoning_keeps_fields_config_does_not_model() -> None:
    model, requests = _capturing_model()

    await _bridged_responses_request(model, {"reasoning": _CLIENT_REASONING})

    assert requests[0]["reasoning"] == _CLIENT_REASONING


@pytest.mark.anyio
async def test_bridged_reasoning_not_forwarded_by_default() -> None:
    model, requests = _capturing_model()

    await _bridged_responses_request(
        model,
        {"reasoning": _CLIENT_REASONING | {"mode": "pro"}},
        forward_generation_config=False,
    )

    assert requests[0]["reasoning"] == {"summary": "auto"}
    assert "background" not in requests[0]


@pytest.mark.anyio
async def test_bridged_reasoning_model_config_overrides_client() -> None:
    model, requests = _capturing_model(
        "openai/gpt-5.6-sol",
        config=GenerateConfig(
            reasoning_effort="high", reasoning_summary="none", reasoning_mode="standard"
        ),
    )

    await _bridged_responses_request(
        model, {"reasoning": _CLIENT_REASONING | {"mode": "pro"}}
    )

    assert requests[0]["reasoning"] == {
        "effort": "high",
        "mode": "standard",
        "context": "all_turns",
    }


@pytest.mark.anyio
async def test_bridged_reasoning_active_eval_config_overrides_client() -> None:
    from inspect_ai.model._generate_config import active_generate_config_context_var
    from inspect_ai.model._model import active_model_context_var

    model, requests = _capturing_model("openai/gpt-5.6-sol")
    model_token = active_model_context_var.set(model)
    config_token = active_generate_config_context_var.set(
        GenerateConfig(
            reasoning_effort="medium",
            reasoning_summary="concise",
            reasoning_mode="standard",
        )
    )
    try:
        await _bridged_responses_request(
            model,
            {
                "reasoning": _CLIENT_REASONING
                | {"mode": "pro", "generate_summary": "auto"}
            },
        )
    finally:
        active_generate_config_context_var.reset(config_token)
        active_model_context_var.reset(model_token)

    assert requests[0]["reasoning"] == {
        "effort": "medium",
        "mode": "standard",
        "summary": "concise",
        "context": "all_turns",
    }


@pytest.mark.anyio
async def test_bridged_reasoning_mode_and_summary_alias_reach_provider() -> None:
    model, requests = _capturing_model("openai/gpt-5.6-sol")

    await _bridged_responses_request(
        model,
        {
            "reasoning": {
                "mode": "pro",
                "effort": "low",
                "generate_summary": "detailed",
                "context": "all_turns",
            }
        },
    )

    assert requests[0]["reasoning"] == {
        "effort": "low",
        "mode": "pro",
        "summary": "detailed",
        "context": "all_turns",
    }


@pytest.mark.anyio
async def test_bridged_reasoning_max_effort_mapped_for_older_models() -> None:
    model, requests = _capturing_model()

    await _bridged_responses_request(
        model, {"reasoning": {"effort": "max", "context": "all_turns"}}
    )

    assert requests[0]["reasoning"] == {
        "effort": "xhigh",
        "summary": "auto",
        "context": "all_turns",
    }


_SAMPLING_PARAMS = {
    "temperature": 0.2,
    "top_p": 0.9,
    "top_logprobs": 2,
    "include": ["message.output_text.logprobs"],
}


@pytest.mark.parametrize(
    "reasoning,sampling_sent",
    [
        # explicitly disabled reasoning keeps the sampling params
        ({"effort": "none", "context": "all_turns"}, True),
        # no effort: the model default decides, as without a reasoning object
        ({}, True),
        ({"summary": "auto"}, True),
        ({"context": "all_turns"}, True),
        ({"effort": "high"}, False),
    ],
)
@pytest.mark.anyio
async def test_bridged_reasoning_effort_decides_sampling_params(
    reasoning: dict[str, Any], sampling_sent: bool
) -> None:
    model, requests = _capturing_model()

    await _bridged_responses_request(
        model, {"reasoning": reasoning, **_SAMPLING_PARAMS}
    )

    request = requests[0]
    assert ("temperature" in request) is sampling_sent
    assert ("top_p" in request) is sampling_sent
    assert ("top_logprobs" in request) is sampling_sent
    assert ("message.output_text.logprobs" in request["include"]) is sampling_sent


@pytest.mark.anyio
async def test_bridged_reasoning_reaches_forced_responses_requests() -> None:
    """Native tools send an OpenAI chat-completions model's request to Responses."""
    model, requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    await _bridged_responses_request(
        model,
        {"reasoning": _CLIENT_REASONING, "tools": [{"type": "web_search"}]},
        web_search={"openai": True},
    )

    assert requests[0]["reasoning"] == _CLIENT_REASONING
    assert [tool["type"] for tool in requests[0]["tools"]] == ["web_search"]


_FUNCTION_TOOL = {
    "type": "function",
    "name": "lookup",
    "description": "Look something up.",
    "parameters": {"type": "object", "properties": {}},
}


@pytest.mark.parametrize(
    "tool_choice",
    ["none", {"type": "function", "name": "lookup"}],
    ids=["none", "forced-function"],
)
@pytest.mark.anyio
async def test_bridged_reasoning_follows_tool_choice_narrowing(
    tool_choice: Any,
) -> None:
    """A tool choice that drops the native tool sends the request to Chat Completions.

    `Model.generate()` keeps only the forced tool, or none for `"none"`, so the
    native web search no longer switches the model to Responses.
    """
    model, requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    with pytest.raises(_ChatRequestCaptured):
        await _bridged_responses_request(
            model,
            {
                "reasoning": _CLIENT_REASONING,
                "tools": [{"type": "web_search"}, _FUNCTION_TOOL],
                "tool_choice": tool_choice,
            },
            web_search={"openai": True},
        )

    assert "reasoning" not in requests[0]
    assert "reasoning" not in (requests[0].get("extra_body") or {})


@pytest.mark.anyio
async def test_bridged_reasoning_reaches_compatible_responses_routes() -> None:
    model, requests = _capturing_model(
        "openai-api/testsvc/gpt-5.4", base_url=_COMPATIBLE_URL, responses_api=True
    )

    await _bridged_responses_request(model, {"reasoning": _CLIENT_REASONING})

    assert requests[0]["reasoning"] == _CLIENT_REASONING


@pytest.mark.anyio
@pytest.mark.parametrize(
    "forward,model_config,expected",
    [
        (True, GenerateConfig(), _CLIENT_REASONING),
        (False, GenerateConfig(), {"summary": "auto"}),
        (
            True,
            GenerateConfig(reasoning_effort="high", reasoning_summary="none"),
            {"effort": "high", "context": "all_turns"},
        ),
    ],
)
async def test_bridged_reasoning_reaches_perplexity(
    forward: bool, model_config: GenerateConfig, expected: dict[str, Any]
) -> None:
    # Perplexity always sends Responses requests, without responses_api=True
    model, requests = _capturing_model("perplexity/sonar", config=model_config)

    await _bridged_responses_request(
        model, {"reasoning": _CLIENT_REASONING}, forward_generation_config=forward
    )

    assert requests[0]["reasoning"] == expected
    assert "reasoning" not in (requests[0].get("extra_body") or {})


@pytest.mark.anyio
async def test_bridged_reasoning_not_sent_to_chat_completions() -> None:
    model, requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    with pytest.raises(_ChatRequestCaptured):
        await _bridged_responses_request(model, {"reasoning": _CLIENT_REASONING})

    # effort still reaches the model through GenerateConfig
    assert requests[0]["reasoning_effort"] == "low"
    assert "reasoning" not in requests[0]
    assert "reasoning" not in (requests[0].get("extra_body") or {})


def _web_search_tool() -> ToolInfo:
    from inspect_ai.tool import web_search
    from inspect_ai.tool._tool_util import tool_to_tool_info

    return tool_to_tool_info(web_search({"openai": True}))


@pytest.mark.anyio
async def test_bridged_reasoning_follows_filter_removing_native_tools() -> None:
    """A filter that drops the native tool sends the request to Chat Completions."""

    async def remove_tools(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> GenerateInput:
        return GenerateInput(input, [], tool_choice, config)

    model, requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    with pytest.raises(_ChatRequestCaptured):
        await _bridged_responses_request(
            model,
            {"reasoning": _CLIENT_REASONING, "tools": [{"type": "web_search"}]},
            web_search={"openai": True},
            filter=remove_tools,
        )

    assert "reasoning" not in (requests[0].get("extra_body") or {})


@pytest.mark.anyio
async def test_bridged_reasoning_follows_filter_adding_native_tools() -> None:
    """A filter that adds a native tool sends the request to Responses."""

    async def add_tools(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> GenerateInput:
        return GenerateInput(input, [*tools, _web_search_tool()], tool_choice, config)

    model, requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    await _bridged_responses_request(
        model, {"reasoning": _CLIENT_REASONING}, filter=add_tools
    )

    assert requests[0]["reasoning"] == _CLIENT_REASONING


@pytest.mark.anyio
async def test_bridged_reasoning_follows_filter_adding_image_output() -> None:
    """A filter that enables image output sends the request to Responses."""

    async def add_images(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> GenerateInput:
        return GenerateInput(
            input, tools, tool_choice, config.merge({"modalities": ["image"]})
        )

    model, requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    await _bridged_responses_request(
        model, {"reasoning": _CLIENT_REASONING}, filter=add_images
    )

    assert requests[0]["reasoning"] == _CLIENT_REASONING


@pytest.mark.anyio
async def test_bridged_reasoning_not_given_to_filter_generation() -> None:
    """A filter that generates through another model gets no client reasoning body."""
    chat_model, chat_requests = _capturing_model("openai/gpt-5.4", responses_api=False)

    async def generate_elsewhere(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        return await chat_model.generate(input, tools, tool_choice, config)

    model, requests = _capturing_model()

    with pytest.raises(_ChatRequestCaptured):
        await _bridged_responses_request(
            model, {"reasoning": _CLIENT_REASONING}, filter=generate_elsewhere
        )

    assert requests == []
    assert "reasoning" not in (chat_requests[0].get("extra_body") or {})


@pytest.mark.anyio
async def test_forwarded_responses_reasoning_reaches_non_responses_models() -> None:
    """Only Responses models get the client's `reasoning` object verbatim.

    Other providers never read `extra_body["reasoning"]`, so with
    `forward_generation_config=True` they must still receive the client's
    effort and summary through `GenerateConfig`.
    """
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.responses_impl import (
        inspect_responses_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    configs: list[GenerateConfig] = []

    def _capture(input, tools, tool_choice, config):
        configs.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="ok")

    model = get_model("mockllm/model", custom_outputs=_capture)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
        forward_generation_config=True,
    )
    bridge.model_aliases = {"gpt-5": model}

    await inspect_responses_api_request_impl(
        json_data={
            "model": "gpt-5",
            "input": [{"role": "user", "content": "hi"}],
            "reasoning": {"effort": "high", "summary": "auto", "context": "all_turns"},
        },
        headers=None,
        web_search=None,
        code_execution=None,
        bridge=bridge,
    )

    assert len(configs) == 1
    assert configs[0].reasoning_effort == "high"
    assert configs[0].reasoning_summary == "auto"
    assert "reasoning" not in (configs[0].extra_body or {})


def test_anthropic_forward_then_clear():
    json_data = {
        "model": "inspect",
        "max_tokens": 4096,
        "temperature": 0.8,
        "top_k": 2,
        "top_p": 0.9,
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "output_config": {"effort": "high"},
        # structural
        "system": "You are a dope model.",
        "stop_sequences": ["foo"],
        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
    }

    config = generate_config_from_anthropic(json_data)
    assert config.max_tokens == 4096
    assert config.temperature == 0.8
    assert config.top_k == 2
    # anthropic thinking budget maps to reasoning_tokens
    assert config.reasoning_tokens == 2048
    # output_config.effort (adaptive-thinking depth) maps to effort
    assert config.effort == "high"

    clear_generation_params(config)
    _assert_cleared(config)
    # reasoning_tokens and effort specifically must be among the cleared fields
    assert config.reasoning_tokens is None
    assert config.effort is None
    # `system` no longer flows through GenerateConfig: it is hoisted into
    # leading ChatMessageSystem messages (one per block) by the request impl
    # (see the impl-level tests in test_bridge_anthropic_messages.py)
    assert config.system_message is None
    assert config.stop_seqs == ["foo"]
    assert config.parallel_tool_calls is False


def test_anthropic_adaptive_thinking_effort_forwarded():
    # `thinking: {"type": "adaptive"}` carries no budget_tokens; the reasoning
    # depth arrives via `output_config.effort`. It must be forwarded rather than
    # silently dropped (regression test for the bridge ignoring adaptive mode).
    json_data = {
        "model": "inspect",
        "max_tokens": 32000,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }

    config = generate_config_from_anthropic(json_data)
    # adaptive mode has no explicit token budget
    assert config.reasoning_tokens is None
    # but the effort knob is preserved
    assert config.effort == "high"


def test_google_forward_then_clear():
    generation_config = {
        "temperature": 0.8,
        "maxOutputTokens": 2048,
        "topP": 0.9,
        "topK": 2,
        # structural
        "stopSequences": ["foo"],
        # structured output (Gemini OpenAPI-style schema, uppercase type names)
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "reasoning": {"type": "STRING"},
                "confidence": {"type": "NUMBER"},
            },
            "required": ["reasoning", "confidence"],
        },
    }

    config = generate_config_from_google(generation_config)
    assert config.temperature == 0.8
    assert config.max_tokens == 2048
    assert config.top_p == 0.9
    assert config.top_k == 2

    # responseSchema is mapped, with types normalized to lowercase JSON Schema
    assert config.response_schema is not None
    json_schema = config.response_schema.json_schema
    assert json_schema.type == "object"
    assert json_schema.properties is not None
    assert json_schema.properties["confidence"].type == "number"
    assert json_schema.required == ["reasoning", "confidence"]

    clear_generation_params(config)
    _assert_cleared(config)
    assert config.stop_seqs == ["foo"]
    # structured output survives clearing (it's functional, not a tuning knob)
    assert config.response_schema is not None


def test_google_response_json_schema_used_directly():
    # `responseJsonSchema` is already standard JSON Schema (lowercase types)
    generation_config = {
        "responseMimeType": "application/json",
        "responseJsonSchema": {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
        },
    }

    config = generate_config_from_google(generation_config)
    assert config.response_schema is not None
    assert config.response_schema.json_schema.type == "object"
    assert config.response_schema.json_schema.properties is not None


@pytest.mark.parametrize("field", ["response_json_schema", "response_schema"])
def test_google_snake_case_response_schema_is_read(field: str):
    # litellm sends Gemini `generationConfig` fields in snake_case
    config = generate_config_from_google(
        {
            "response_mime_type": "application/json",
            field: {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
            },
        }
    )
    assert config.response_schema is not None
    assert config.response_schema.json_schema.type == "object"
    assert config.response_schema.json_schema.required == ["answer"]


def test_google_snake_case_max_output_tokens_is_read():
    config = generate_config_from_google({"max_output_tokens": 123})
    assert config.max_tokens == 123


def test_google_no_schema_leaves_response_schema_unset():
    config = generate_config_from_google({"temperature": 0.5})
    assert config.response_schema is None


def test_anthropic_output_config_format_maps_to_response_schema():
    """`output_config.format` is Anthropic's native structured-output request.

    It had no extraction site at all, so a client asking for JSON silently got
    prose. Its sibling `output_config.effort` WAS read, which is what made the
    gap easy to miss.
    """
    config = generate_config_from_anthropic(
        {
            "model": "inspect",
            "messages": [],
            "output_config": {
                "format": {
                    "type": "json_schema",
                    "schema": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                        "required": ["answer"],
                    },
                }
            },
        }
    )
    assert config.response_schema is not None
    assert config.response_schema.json_schema.type == "object"
    # structured output is not a tuning knob, so it must survive clearing
    clear_generation_params(config)
    assert config.response_schema is not None


def test_anthropic_invalid_output_config_schema_is_rejected_not_raised():
    """A bad schema must answer 400, not escape as a raw `ValidationError`.

    `JSONSchema.model_validate` raises `ValidationError`, and an uncaught one is
    worse than the bad value: `provider_error_payload` reports `status: None`,
    which the sandbox service treats as a translation failure -- traceback in the
    log, no status for the client. That is the unreadable outcome this module
    exists to prevent, so it must be the same `BridgePolicyError` 400 that an
    invalid generation param gets.
    """
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_anthropic(
            {
                "model": "inspect",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
                "output_config": {
                    "format": {"type": "json_schema", "schema": {"type": 5}}
                },
            }
        )
    assert "output_config.format.schema" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize("name", [5, 0, False])
def test_anthropic_invalid_output_config_name_is_rejected_not_raised(name: object):
    """A bad `format.name` must answer 400, not escape as a raw `ValidationError`.

    `ResponseSchema` validates `name` on construction, so a non-string one
    escapes the same way an invalid schema would -- `status: None`, a traceback
    in the log and no status for the client. New surface with this mapping:
    before it, the whole `output_config.format` was ignored. Falsy non-strings
    (`0`, `false`) must be rejected too, not defaulted to "response".
    """
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_anthropic(
            {
                "model": "inspect",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
                "output_config": {
                    "format": {
                        "type": "json_schema",
                        "name": name,
                        "schema": {"type": "object"},
                    }
                },
            }
        )
    assert "output_config.format.name" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


def test_anthropic_output_config_effort_and_format_coexist():
    config = generate_config_from_anthropic(
        {
            "model": "inspect",
            "messages": [],
            "output_config": {
                "effort": "low",
                "format": {"type": "json_schema", "schema": {"type": "object"}},
            },
        }
    )
    assert config.effort == "low"
    assert config.response_schema is not None


def test_google_thinking_config_maps_to_reasoning_tokens():
    """Gemini's thinking budget had no extraction site.

    The provider rebuilds a `ThinkingConfig` from `reasoning_tokens`, so the
    budget only needed mapping onto it; without this a client asking for a
    thinking budget silently got the model default.
    """
    config = generate_config_from_google({"thinkingConfig": {"thinkingBudget": 2048}})
    assert config.reasoning_tokens == 2048

    snake = generate_config_from_google({"thinking_config": {"thinking_budget": 512}})
    assert snake.reasoning_tokens == 512

    # it IS a tuning knob, so it must clear
    clear_generation_params(config)
    assert config.reasoning_tokens is None


def test_openai_responses_text_verbosity_is_read():
    """`text.verbosity` was never read off the request.

    It has a GenerateConfig slot and the provider already sends it; only the
    extraction was missing.
    """
    config = generate_config_from_openai_responses(
        {"model": "inspect", "input": "hello", "text": {"verbosity": "low"}}
    )
    assert config.verbosity == "low"

    # And it must clear like every other generation param. A bridge left on the
    # default `forward_generation_config=False` drops the client's tuning knobs so
    # they fall back to the eval's own config; verbosity extracted but not cleared
    # would leak the scaffold's value to the served model whenever the eval config
    # leaves it unset -- the common case, and the exact defect class this change is
    # about (one swept parameter measured under several labels).
    clear_generation_params(config)
    assert config.verbosity is None


def test_openai_responses_text_format_and_verbosity_coexist():
    config = generate_config_from_openai_responses(
        {
            "model": "inspect",
            "input": "hello",
            "text": {
                "verbosity": "low",
                "format": {
                    "type": "json_schema",
                    "name": "message",
                    "schema": {"type": "object"},
                },
            },
        }
    )
    assert config.verbosity == "low"
    assert config.response_schema is not None


@pytest.mark.parametrize(
    "extractor,json_data,expected_field",
    [
        (
            generate_config_from_anthropic,
            {"model": "m", "messages": [], "stop_sequences": 5},
            "stop_seqs",
        ),
        (
            generate_config_from_anthropic,
            {"model": "m", "messages": [], "output_config": {"effort": "banana"}},
            "effort",
        ),
        (
            generate_config_from_anthropic,
            {"model": "m", "messages": [], "temperature": "hot"},
            "temperature",
        ),
        (
            generate_config_from_openai_completions,
            {"model": "m", "messages": [], "seed": "not-an-int"},
            "seed",
        ),
        (
            generate_config_from_openai_completions,
            {"model": "m", "messages": [], "reasoning_effort": "banana"},
            "reasoning_effort",
        ),
    ],
)
def test_invalid_client_value_is_rejected_not_recorded(
    extractor, json_data, expected_field
):
    """A bad request value must 400, not poison the transcript.

    pydantic does not validate on assignment, so an extractor will happily put
    any value into a typed field. That value serializes into the `ModelEvent`
    and then fails `model_validate` when the event is READ -- aborting the read
    of the WHOLE sample transcript, not just that event (`inspect ctl sample
    events` 500s; every log reader hits the same error). Measured live: one
    `output_config.effort: "banana"` request made 55 subsequent events
    unreadable.

    `stop_seqs` and `seed` reach this without any bridge configuration, since
    they are structural rather than generation params.
    """
    config = extractor(json_data)
    # the raw extractor accepts it -- that is the hazard being guarded
    assert getattr(config, expected_field) is not None

    with pytest.raises(BridgePolicyError, match=expected_field):
        validate_client_config(config)


def test_valid_client_config_passes_validation():
    config = generate_config_from_anthropic(
        {
            "model": "m",
            "messages": [],
            "max_tokens": 7,
            "temperature": 0.5,
            "stop_sequences": ["x"],
            "output_config": {"effort": "low"},
        }
    )
    validate_client_config(config)  # must not raise


@pytest.mark.anyio
async def test_bridged_request_rejects_invalid_value_at_the_call_site():
    """The rejection must be wired into the REQUEST PATH, not just available.

    Asserting on `validate_client_config` alone passes even when no caller
    invokes it, so this drives the real
    `inspect_anthropic_api_request_impl` and asserts it raises before reaching
    the model. A model that is never called is the evidence: it proves the
    request was rejected rather than sent and recorded.
    """
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.anthropic_api_impl import (
        inspect_anthropic_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    called = []

    def _never(input, tools, tool_choice, config):
        called.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="unreachable")

    model = get_model("mockllm/model", custom_outputs=_never)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
        forward_generation_config=True,
    )
    bridge.model_aliases = {"claude-sonnet-5": model}

    with pytest.raises(BridgePolicyError, match="effort"):
        await inspect_anthropic_api_request_impl(
            json_data={
                "model": "claude-sonnet-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
                "output_config": {"effort": "banana"},
            },
            headers=None,
            web_search=None,
            code_execution=None,
            bridge=bridge,
        )

    assert called == [], "request must be rejected before the model is called"


@pytest.mark.anyio
async def test_anthropic_mistyped_tool_choice_rejected_on_request_path():
    """The `tool_choice` container guard must fire in REQUEST-PATH order.

    On the request path, `tool_choice_from_anthropic_tool_choice` subscripts
    the value *before* `generate_config_from_anthropic` runs, so a guard that
    lives only in the config extractor never fires -- the mistyped container
    escapes as a raw `TypeError` first. Drive the real impl to pin the
    ordering, not just the extractor in isolation.
    """
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.anthropic_api_impl import (
        inspect_anthropic_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    called = []

    def _never(input, tools, tool_choice, config):
        called.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="unreachable")

    model = get_model("mockllm/model", custom_outputs=_never)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
        forward_generation_config=True,
    )
    bridge.model_aliases = {"claude-sonnet-5": model}

    with pytest.raises(BridgePolicyError, match="tool_choice") as ex:
        await inspect_anthropic_api_request_impl(
            json_data={
                "model": "claude-sonnet-5",
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": "auto",
            },
            headers=None,
            web_search=None,
            code_execution=None,
            bridge=bridge,
        )

    assert provider_error_payload(ex.value)["status"] == 400
    assert called == [], "request must be rejected before the model is called"


@pytest.mark.parametrize(
    "tool_choice",
    [{"type": "banana"}, {}],
)
def test_anthropic_unknown_tool_choice_type_rejected(tool_choice: dict[str, Any]):
    """An unknown or missing `tool_choice.type` answers 400, not silence.

    These previously fell through the match silently (unknown type) or raised
    a status-less `KeyError` (missing type); the real API answers 400.
    """
    from inspect_ai.agent._bridge.anthropic_api_impl import (
        tool_choice_from_anthropic_tool_choice,
    )

    with pytest.raises(BridgePolicyError) as ex:
        tool_choice_from_anthropic_tool_choice(tool_choice)
    assert "tool_choice.type" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "tool_choice",
    [{"type": "tool"}, {"type": "tool", "name": 5}],
)
def test_anthropic_tool_choice_tool_requires_string_name(tool_choice: dict[str, Any]):
    """`tool_choice.type: "tool"` with a missing or non-string `name` answers 400.

    A missing `name` previously raised a status-less `KeyError`, and a
    non-string one was accepted into the unvalidated `ToolFunction` dataclass --
    serializing into the `ModelEvent` and failing transcript read-back, the
    failure `validate_client_config` cannot backstop since `tool_choice` is not
    on `GenerateConfig`.
    """
    from inspect_ai.agent._bridge.anthropic_api_impl import (
        tool_choice_from_anthropic_tool_choice,
    )

    with pytest.raises(BridgePolicyError) as ex:
        tool_choice_from_anthropic_tool_choice(tool_choice)
    assert "tool_choice.name" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


def test_anthropic_tool_choice_tool_with_valid_name():
    from inspect_ai.agent._bridge.anthropic_api_impl import (
        tool_choice_from_anthropic_tool_choice,
    )

    assert tool_choice_from_anthropic_tool_choice(
        {"type": "tool", "name": "grep"}
    ) == ToolFunction(name="grep")


# ---------------------------------------------------------------------------
# tool_choice shape guards on the OpenAI (completions / responses) and Google
# request paths. Each converter reads client-controlled JSON; a mistyped value
# used to escape as a raw TypeError/KeyError/AttributeError/AssertionError
# (status None), and a non-string tool name was accepted into the unvalidated
# `ToolFunction` dataclass and poisoned the transcript.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_choice,field",
    [
        ("banana", "tool_choice"),
        (5, "tool_choice"),
        (["auto"], "tool_choice"),
        ({}, "tool_choice.type"),
        ({"type": "custom", "custom": {"name": "grep"}}, "tool_choice.type"),
        ({"type": "allowed_tools"}, "tool_choice.type"),
        ({"type": "function"}, "tool_choice.function.name"),
        ({"type": "function", "function": "grep"}, "tool_choice.function"),
        ({"type": "function", "function": {}}, "tool_choice.function.name"),
        ({"type": "function", "function": {"name": 5}}, "tool_choice.function.name"),
    ],
)
def test_openai_completions_invalid_tool_choice_rejected(tool_choice: Any, field: str):
    from inspect_ai.agent._bridge.completions import tool_choice_from_openai_tool_choice

    with pytest.raises(BridgePolicyError) as ex:
        tool_choice_from_openai_tool_choice(tool_choice)
    assert f"({field}:" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "tool_choice,expected",
    [
        (None, None),
        ("auto", "auto"),
        ("none", "none"),
        ("required", "any"),
        (
            {"type": "function", "function": {"name": "grep"}},
            ToolFunction(name="grep"),
        ),
    ],
)
def test_openai_completions_valid_tool_choice(tool_choice: Any, expected: Any):
    from inspect_ai.agent._bridge.completions import tool_choice_from_openai_tool_choice

    assert tool_choice_from_openai_tool_choice(tool_choice) == expected


@pytest.mark.anyio
async def test_openai_completions_mistyped_tool_choice_rejected_on_request_path():
    """Drive the real impl so the guard is pinned on the request path (400, no model call)."""
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.completions import inspect_completions_api_request
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    called = []

    def _never(input, tools, tool_choice, config):
        called.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="unreachable")

    model = get_model("mockllm/model", custom_outputs=_never)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gpt-5": model}

    with pytest.raises(BridgePolicyError, match="tool_choice") as ex:
        await inspect_completions_api_request(
            json_data={
                "model": "gpt-5",
                "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": {"type": "custom", "custom": {"name": "grep"}},
            },
            headers=None,
            bridge=bridge,
        )

    assert provider_error_payload(ex.value)["status"] == 400
    assert called == [], "request must be rejected before the model is called"


@pytest.mark.parametrize(
    "tool_choice,field",
    [
        ("banana", "tool_choice"),
        (5, "tool_choice"),
        (["auto"], "tool_choice"),
        ({}, "tool_choice.type"),
        ({"type": 5}, "tool_choice.type"),
        ({"type": "function"}, "tool_choice.name"),
        ({"type": "function", "name": 5}, "tool_choice.name"),
        ({"type": "mcp", "server_label": "srv"}, "tool_choice.name"),
        ({"type": "mcp", "server_label": "srv", "name": 5}, "tool_choice.name"),
        ({"type": "allowed_tools", "tools": []}, "tool_choice.type"),
        ({"type": "custom", "name": "grep"}, "tool_choice.type"),
    ],
)
def test_openai_responses_invalid_tool_choice_rejected(tool_choice: Any, field: str):
    from inspect_ai.agent._bridge.responses_impl import (
        tool_choice_from_responses_tool_choice,
    )

    with pytest.raises(BridgePolicyError) as ex:
        tool_choice_from_responses_tool_choice(tool_choice)
    assert f"({field}:" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "tool_choice,expected",
    [
        (None, None),
        ("auto", "auto"),
        ("none", "none"),
        ("required", "any"),
        ({"type": "function", "name": "grep"}, ToolFunction(name="grep")),
        (
            {"type": "mcp", "server_label": "srv", "name": "grep"},
            ToolFunction(name="grep"),
        ),
        ({"type": "web_search_preview"}, ToolFunction(name="web_search")),
        ({"type": "web_search_preview_2025_03_11"}, ToolFunction(name="web_search")),
        ({"type": "code_interpreter"}, ToolFunction(name="code_execution")),
        ({"type": "file_search"}, ToolFunction(name="file_search")),
    ],
)
def test_openai_responses_valid_tool_choice(tool_choice: Any, expected: Any):
    from inspect_ai.agent._bridge.responses_impl import (
        tool_choice_from_responses_tool_choice,
    )

    assert tool_choice_from_responses_tool_choice(tool_choice) == expected


@pytest.mark.anyio
async def test_openai_responses_mistyped_tool_choice_rejected_on_request_path():
    """Drive the real impl so the guard is pinned on the request path (400, no model call)."""
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.responses_impl import (
        inspect_responses_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    called = []

    def _never(input, tools, tool_choice, config):
        called.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="unreachable")

    model = get_model("mockllm/model", custom_outputs=_never)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gpt-5": model}

    with pytest.raises(BridgePolicyError, match="tool_choice") as ex:
        await inspect_responses_api_request_impl(
            json_data={
                "model": "gpt-5",
                "input": [{"role": "user", "content": "hi"}],
                "tool_choice": {"type": "function"},
            },
            headers=None,
            web_search=None,
            code_execution=None,
            bridge=bridge,
        )

    assert provider_error_payload(ex.value)["status"] == 400
    assert called == [], "request must be rejected before the model is called"


@pytest.mark.parametrize(
    "tool_config,field",
    [
        ("AUTO", "toolConfig"),
        (["AUTO"], "toolConfig"),
        ({"functionCallingConfig": "ANY"}, "toolConfig.functionCallingConfig"),
        (
            {"functionCallingConfig": {"mode": 5}},
            "toolConfig.functionCallingConfig.mode",
        ),
        (
            {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": "grep"}},
            "toolConfig.functionCallingConfig.allowedFunctionNames",
        ),
        (
            {
                "functionCallingConfig": {
                    "mode": "VALIDATED",
                    "allowedFunctionNames": ["grep", 5],
                }
            },
            "toolConfig.functionCallingConfig.allowedFunctionNames.1",
        ),
    ],
)
def test_google_invalid_tool_config_rejected(tool_config: Any, field: str):
    from inspect_ai.agent._bridge.google_api_impl import (
        tool_choice_from_google_tool_config,
    )

    with pytest.raises(BridgePolicyError) as ex:
        tool_choice_from_google_tool_config(tool_config)
    assert f"({field}:" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "tool_config,expected",
    [
        (None, None),
        ({}, None),
        ({"functionCallingConfig": {}}, "auto"),
        ({"functionCallingConfig": {"mode": None}}, "auto"),
        ({"functionCallingConfig": {"mode": "AUTO"}}, "auto"),
        ({"functionCallingConfig": {"mode": "ANY"}}, "any"),
        ({"functionCallingConfig": {"mode": "NONE"}}, "none"),
        (
            {
                "functionCallingConfig": {
                    "mode": "VALIDATED",
                    "allowedFunctionNames": ["grep"],
                }
            },
            ToolFunction(name="grep"),
        ),
        (
            {
                "functionCallingConfig": {
                    "mode": "VALIDATED",
                    "allowedFunctionNames": ["grep", "ls"],
                }
            },
            "auto",
        ),
        # Issue repro: ANY with one allowed name forces that function.
        # Repeated names, several names, and AUTO/NONE stay on the request path.
        (
            {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["get_weather"],
                }
            },
            ToolFunction(name="get_weather"),
        ),
        # Dedupe is ANY-only. VALIDATED still counts the raw list.
        (
            {
                "functionCallingConfig": {
                    "mode": "VALIDATED",
                    "allowedFunctionNames": ["grep", "grep"],
                }
            },
            "auto",
        ),
    ],
)
def test_google_valid_tool_config(tool_config: Any, expected: Any):
    from inspect_ai.agent._bridge.google_api_impl import (
        tool_choice_from_google_tool_config,
    )

    assert tool_choice_from_google_tool_config(tool_config) == expected


@pytest.mark.anyio
async def test_google_mistyped_tool_config_rejected_on_request_path():
    """Drive the real impl so the guard is pinned on the request path (400, no model call)."""
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.google_api_impl import (
        inspect_google_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    called = []

    def _never(input, tools, tool_choice, config):
        called.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="unreachable")

    model = get_model("mockllm/model", custom_outputs=_never)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gemini-3-pro": model}

    with pytest.raises(BridgePolicyError, match="toolConfig") as ex:
        await inspect_google_api_request_impl(
            json_data={
                "model": "gemini-3-pro",
                "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                "toolConfig": "AUTO",
            },
            web_search_providers=None,
            code_execution_providers=None,
            bridge=bridge,
        )

    assert provider_error_payload(ex.value)["status"] == 400
    assert called == [], "request must be rejected before the model is called"


_GOOGLE_FUNCTIONS = ("get_weather", "get_time", "get_location")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "allowed", "expected_choice", "expected_tools"),
    [
        ("ANY", ["get_weather"], ToolFunction(name="get_weather"), ["get_weather"]),
        (
            "ANY",
            ["get_weather", "get_weather"],
            ToolFunction(name="get_weather"),
            ["get_weather"],
        ),
        (
            "ANY",
            ["get_time", "get_weather"],
            "any",
            ["get_weather", "get_time"],
        ),
        ("ANY", [], "any", list(_GOOGLE_FUNCTIONS)),
        ("AUTO", ["get_weather"], "auto", list(_GOOGLE_FUNCTIONS)),
        ("NONE", ["get_weather"], "none", []),
    ],
)
async def test_google_any_allowed_function_names(
    mode: str,
    allowed: list[str],
    expected_choice: ToolChoice,
    expected_tools: list[str],
) -> None:
    """ANY with allowedFunctionNames restricts which tools the model receives.

    One distinct name forces that function, including a name repeated in the
    list. Several names keep ``"any"`` and drop every other declared tool
    (declaration order). An empty list, AUTO, and NONE do not apply the
    allow-list.
    """
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.google_api_impl import (
        inspect_google_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    seen: list[tuple[Any, list[str]]] = []

    def _capture(
        input: Any, tools: list[Any], tool_choice: Any, config: Any
    ) -> ModelOutput:
        seen.append((tool_choice, [tool.name for tool in tools]))
        return ModelOutput.from_content(model="mockllm/model", content="ok")

    model = get_model("mockllm/model", custom_outputs=_capture)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gemini-3-pro": model}

    await inspect_google_api_request_impl(
        json_data={
            "model": "gemini-3-pro",
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": name,
                            "description": name,
                            "parameters": {
                                "type": "object",
                                "properties": {"value": {"type": "string"}},
                            },
                        }
                        for name in _GOOGLE_FUNCTIONS
                    ]
                }
            ],
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": mode,
                    "allowedFunctionNames": allowed,
                }
            },
        },
        web_search_providers=None,
        code_execution_providers=None,
        bridge=bridge,
    )

    assert seen == [(expected_choice, expected_tools)]


@pytest.mark.anyio
async def test_google_any_allow_list_drops_builtin_with_same_name() -> None:
    """ANY keeps the declared function, not a built-in of the same name.

    googleSearch is a `web_search` tool. A function declaration also named
    `web_search` must be the only tool the model receives.
    """
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.google_api_impl import (
        inspect_google_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool._tool_info import internal_tool_type

    seen: list[tuple[Any, list[Any]]] = []

    def _capture(
        input: Any, tools: list[Any], tool_choice: Any, config: Any
    ) -> ModelOutput:
        seen.append((tool_choice, tools))
        return ModelOutput.from_content(model="mockllm/model", content="ok")

    model = get_model("mockllm/model", custom_outputs=_capture)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gemini-3-pro": model}

    await inspect_google_api_request_impl(
        json_data={
            "model": "gemini-3-pro",
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "web_search",
                            "description": "declared function",
                            "parameters": {
                                "type": "object",
                                "properties": {"value": {"type": "string"}},
                            },
                        }
                    ]
                },
                {"googleSearch": {}},
            ],
            "toolConfig": {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["web_search"],
                }
            },
        },
        web_search_providers={},
        code_execution_providers=None,
        bridge=bridge,
    )

    assert len(seen) == 1
    tool_choice, tools = seen[0]
    assert tool_choice == ToolFunction(name="web_search")
    assert [tool.name for tool in tools] == ["web_search"]
    assert tools[0].description == "declared function"
    assert internal_tool_type(tools[0]) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("allowed", "missing"),
    [
        (["typo"], ["typo"]),
        (["get_weather", "typo"], ["typo"]),
        (["typo", "nope"], ["typo", "nope"]),
    ],
)
async def test_google_any_undeclared_allowed_function_names_rejected(
    allowed: list[str], missing: list[str]
) -> None:
    """ANY allow-list names must be function declarations, or the request is 400.

    Checked before tools are narrowed and before a missing forced tool falls
    back to "auto", so one typo cannot leave the other tools callable.
    """
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.google_api_impl import (
        inspect_google_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    called: list[Any] = []

    def _never(input: Any, tools: Any, tool_choice: Any, config: Any) -> ModelOutput:
        called.append(tool_choice)
        return ModelOutput.from_content(model="mockllm/model", content="unreachable")

    model = get_model("mockllm/model", custom_outputs=_never)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gemini-3-pro": model}

    with pytest.raises(BridgePolicyError) as ex:
        await inspect_google_api_request_impl(
            json_data={
                "model": "gemini-3-pro",
                "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": name,
                                "description": name,
                                "parameters": {
                                    "type": "object",
                                    "properties": {"value": {"type": "string"}},
                                },
                            }
                            for name in _GOOGLE_FUNCTIONS
                        ]
                    }
                ],
                "toolConfig": {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": allowed,
                    }
                },
            },
            web_search_providers=None,
            code_execution_providers=None,
            bridge=bridge,
        )

    message = str(ex.value)
    noun = "function" if len(missing) == 1 else "functions"
    quoted = ", ".join(repr(name) for name in missing)
    assert "(toolConfig.functionCallingConfig.allowedFunctionNames:" in message
    assert f"undeclared {noun} {quoted}" in message
    assert provider_error_payload(ex.value)["status"] == 400
    assert called == [], "request must be rejected before the model is called"


async def _google_request_config(generation_config: dict[str, Any]) -> GenerateConfig:
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.google_api_impl import (
        inspect_google_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_output import ModelOutput

    configs: list[GenerateConfig] = []

    def _capture(input, tools, tool_choice, config):
        configs.append(config)
        return ModelOutput.from_content(model="mockllm/model", content="ok")

    model = get_model("mockllm/model", custom_outputs=_capture)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"gemini-3-pro": model}

    await inspect_google_api_request_impl(
        json_data={
            "model": "gemini-3-pro",
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "generationConfig": generation_config,
        },
        web_search_providers=None,
        code_execution_providers=None,
        bridge=bridge,
    )
    assert len(configs) == 1
    return configs[0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "generation_config,seed",
    [({"temperature": 0.8, "seed": 42}, 42), ({"temperature": 0.8}, None)],
)
async def test_google_seed_forwarded_on_request_path(
    generation_config: dict[str, Any], seed: int | None
):
    """`seed` is structural, so it reaches the model even when generation params are dropped."""
    config = await _google_request_config(generation_config)
    assert config.seed == seed
    assert config.temperature is None


@pytest.mark.anyio
async def test_google_invalid_seed_rejected_on_request_path():
    with pytest.raises(BridgePolicyError, match="seed") as ex:
        await _google_request_config({"seed": "not-an-int"})
    assert provider_error_payload(ex.value)["status"] == 400


def test_google_generation_config_fields_the_provider_sends_are_all_read():
    """Every `generationConfig` field the Google provider sends must be read.

    The provider passes `candidate_count`, `presence_penalty`,
    `frequency_penalty`, `response_logprobs` and `logprobs` to the SDK, but the
    extractor read none of them, so a client setting any silently got the model
    default.
    """
    config = generate_config_from_google(
        {
            "candidateCount": 2,
            "presencePenalty": 0.5,
            "frequencyPenalty": 0.25,
            "responseLogprobs": True,
            "logprobs": 3,
        }
    )
    # candidateCount is deliberately NOT forwarded: the response builder emits
    # exactly one candidate, so forwarding it would bill for N and return 1.
    assert config.num_choices is None
    assert config.presence_penalty == 0.5
    assert config.frequency_penalty == 0.25
    assert config.logprobs is True
    assert config.top_logprobs == 3

    snake = generate_config_from_google(
        {"presence_penalty": 0.1, "frequency_penalty": 0.2}
    )
    assert snake.presence_penalty == 0.1
    assert snake.frequency_penalty == 0.2

    # all five are tuning knobs, so all must clear
    clear_generation_params(config)
    _assert_cleared(config)


def test_google_usage_metadata_reports_thinking_tokens():
    """A bridged Gemini client must be able to see thinking tokens.

    The provider already parses `thoughts_token_count` into
    `usage.reasoning_tokens`, but the bridge's usage metadata omitted it, so a
    client measuring thinking tokens through the bridge got nothing -- the same
    defect class as the Anthropic `output_tokens_details` bug.
    """
    from inspect_ai.agent._bridge.google_api_impl import gemini_usage_metadata
    from inspect_ai.model._model_output import ModelUsage

    with_thinking = gemini_usage_metadata(
        ModelUsage(
            input_tokens=10, output_tokens=40, total_tokens=50, reasoning_tokens=30
        )
    )
    assert with_thinking["thoughtsTokenCount"] == 30

    # ...and the pair must obey Gemini's own arithmetic. `candidatesTokenCount`
    # EXCLUDES thinking tokens upstream, while Inspect's `output_tokens` includes
    # them, so emitting both without subtracting made the two sum past
    # `totalTokenCount` -- a response no real Gemini call could produce. Asserting
    # only `thoughtsTokenCount` let that through.
    assert with_thinking["candidatesTokenCount"] == 10
    assert (
        with_thinking["candidatesTokenCount"] + with_thinking["thoughtsTokenCount"]
        == 40
    )

    # absent rather than zeroed, so "no thinking" and "not reported" stay distinct
    without = gemini_usage_metadata(
        ModelUsage(input_tokens=10, output_tokens=40, total_tokens=50)
    )
    assert "thoughtsTokenCount" not in without
    # nothing to subtract, so output_tokens passes straight through
    assert without["candidatesTokenCount"] == 40


def test_google_usage_metadata_counts_cached_prompt_tokens():
    from inspect_ai.agent._bridge.google_api_impl import gemini_usage_metadata
    from inspect_ai.model._model_output import ModelUsage

    cached = gemini_usage_metadata(
        ModelUsage(
            input_tokens=70,
            input_tokens_cache_read=20,
            output_tokens=5,
            total_tokens=95,
        )
    )
    assert cached["promptTokenCount"] == 90
    assert cached["cachedContentTokenCount"] == 20
    assert (
        cached["promptTokenCount"] + cached["candidatesTokenCount"]
        == cached["totalTokenCount"]
    )

    # absent rather than zeroed, so "no cache hit" and "not reported" stay distinct
    uncached = gemini_usage_metadata(
        ModelUsage(input_tokens=70, output_tokens=5, total_tokens=75)
    )
    assert uncached["promptTokenCount"] == 70
    assert "cachedContentTokenCount" not in uncached


def test_openai_responses_usage_round_trips_cached_prompt_tokens():
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.model._openai_responses import (
        model_usage_from_response_usage,
        responses_model_usage,
    )

    usage = ModelUsage(
        input_tokens=70, input_tokens_cache_read=20, output_tokens=5, total_tokens=95
    )
    bridged = responses_model_usage(usage)
    assert bridged is not None
    assert bridged.input_tokens == 90
    assert bridged.input_tokens_details.cached_tokens == 20
    assert bridged.input_tokens + bridged.output_tokens == bridged.total_tokens

    round_trip = model_usage_from_response_usage(bridged)
    assert round_trip is not None
    assert round_trip.input_tokens == usage.input_tokens
    assert round_trip.input_tokens_cache_read == usage.input_tokens_cache_read


@pytest.fixture
def _warn_once_messages() -> Any:
    # warn_once dedupes via a module-level list; clear it and yield it so the
    # test can assert on what was emitted. caplog isn't reliable here because
    # init_logger sets propagate=False on the inspect_ai logger once any
    # earlier test triggers it.
    from inspect_ai._util import logger as _inspect_logger

    _inspect_logger._warned.clear()
    yield _inspect_logger._warned
    _inspect_logger._warned.clear()


def test_unmodelled_schema_keywords_reports_only_real_losses():
    """Dropped keywords must be detected, without crying wolf.

    `JSONSchema` is a pydantic model with the default `extra="ignore"`, so any
    keyword it lacks a field for is silently dropped. The detection has to walk
    nested schemas to be useful, and skip client-controlled values to be
    trustworthy -- a warning that fires on every schema teaches people to ignore
    it.
    """

    # pydantic emits `title` on every field, so a flat model loses nothing
    class Flat(BaseModel):
        name: str
        age: int

    assert _unmodelled_schema_keywords(Flat.model_json_schema()) == set()

    # ...but any nested model or enum emits `$defs`/`$ref`, which does lose
    # something: the `$ref` property collapses to an empty schema.
    class Address(BaseModel):
        street: str

    class Person(BaseModel):
        name: str
        address: Address

    assert _unmodelled_schema_keywords(Person.model_json_schema()) == {"$defs", "$ref"}

    # nested schema positions are walked
    assert _unmodelled_schema_keywords(
        {
            "type": "array",
            "items": {"type": "object", "properties": {"a": {"minItems": 2}}},
            "anyOf": [{"const": 3}],
        }
    ) == {"minItems", "const"}

    # `properties` keys are client-chosen names, not keywords
    assert (
        _unmodelled_schema_keywords(
            {
                "type": "object",
                "properties": {
                    "$ref": {"type": "string"},
                    "allOf": {"type": "integer"},
                },
            }
        )
        == set()
    )

    # `default`/`examples` hold client values that may themselves look like
    # schemas; walking them would report keywords that were never dropped
    assert (
        _unmodelled_schema_keywords(
            {
                "type": "object",
                "properties": {
                    "x": {
                        "type": "object",
                        "default": {"const": 1, "$ref": "#/nope"},
                        "examples": [{"allOf": []}],
                    }
                },
            }
        )
        == set()
    )


def test_client_json_schema_warns_when_keywords_are_dropped(_warn_once_messages):
    """A silently weakened schema must at least be diagnosable.

    A dropped `$ref` leaves the property an unconstrained `{}` while it stays
    `required`, so the model is free to return anything there and the client's own
    validation fails on the response. Without the warning there is nothing tying
    that failure back to the bridge.
    """

    class Address(BaseModel):
        street: str

    class Person(BaseModel):
        name: str
        address: Address

    schema = client_json_schema(
        Person.model_json_schema(), "output_config.format.schema"
    )

    assert len(_warn_once_messages) == 1
    assert "output_config.format.schema" in _warn_once_messages[0]
    assert "$ref" in _warn_once_messages[0]
    assert "$defs" in _warn_once_messages[0]

    # the dropped `$ref` is the loss the warning is about: `address` is dumped as
    # an empty schema rather than the nested object the client asked for
    assert schema.properties is not None
    assert json_schema_dump(schema.properties["address"]) == {}
    assert schema.required == ["name", "address"]


def test_client_json_schema_silent_for_fully_modelled_schema(_warn_once_messages):
    client_json_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "string", "pattern": "x"}},
            "required": ["a"],
        },
        "output_config.format.schema",
    )
    assert _warn_once_messages == []


@pytest.mark.parametrize(
    "json_schema,expected_field",
    [
        ({"name": "n", "schema": {"type": 5}}, "response_format.json_schema.schema"),
        ({"name": 5, "schema": {"type": "object"}}, "response_format.json_schema.name"),
        ({"name": 0, "schema": {"type": "object"}}, "response_format.json_schema.name"),
        (
            {"name": "n", "description": 5, "schema": {"type": "object"}},
            "response_format.json_schema.description",
        ),
        (
            {"name": "n", "strict": "banana", "schema": {"type": "object"}},
            "response_format.json_schema.strict",
        ),
    ],
)
def test_openai_completions_invalid_response_format_is_rejected_not_raised(
    json_schema: dict[str, Any], expected_field: str
):
    """A bad `response_format.json_schema` must answer 400, not escape raw.

    `ResponseSchema` validates on construction and `JSONSchema.model_validate`
    raises `ValidationError`, so any client-controlled field here escaped as a
    raw pydantic error -- `provider_error_payload` reports `status: None`, the
    status-less outcome `client_json_schema` exists to prevent.
    """
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_openai_completions(
            {
                "model": "inspect",
                "response_format": {"type": "json_schema", "json_schema": json_schema},
            }
        )
    assert expected_field in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "format,expected_field",
    [
        (
            {"type": "json_schema", "name": "n", "schema": {"type": 5}},
            "text.format.schema",
        ),
        (
            {"type": "json_schema", "name": 5, "schema": {"type": "object"}},
            "text.format.name",
        ),
        (
            {
                "type": "json_schema",
                "name": "n",
                "description": 5,
                "schema": {"type": "object"},
            },
            "text.format.description",
        ),
        (
            {
                "type": "json_schema",
                "name": "n",
                "strict": "banana",
                "schema": {"type": "object"},
            },
            "text.format.strict",
        ),
    ],
)
def test_openai_responses_invalid_text_format_is_rejected_not_raised(
    format: dict[str, Any], expected_field: str
):
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_openai_responses(
            {"model": "inspect", "text": {"format": format}}
        )
    assert expected_field in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "generation_config,expected_field",
    [
        ({"responseJsonSchema": {"type": 5}}, "responseJsonSchema"),
        ({"responseSchema": {"type": 5}}, "responseSchema"),
    ],
)
def test_google_invalid_response_schema_is_rejected_not_raised(
    generation_config: dict[str, Any], expected_field: str
):
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_google(generation_config)
    assert expected_field in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "json_data,expected_field",
    [
        ({"model": "inspect", "response_format": "json_object"}, "response_format"),
        (
            {
                "model": "inspect",
                "response_format": {"type": "json_schema", "json_schema": "s"},
            },
            "response_format.json_schema",
        ),
    ],
)
def test_openai_completions_non_object_container_is_rejected_not_raised(
    json_data: dict[str, Any], expected_field: str
):
    """A mistyped container must 400 too, not escape as `AttributeError`.

    The leaf values now 400 via `client_json_schema`/`client_response_schema`,
    but a non-dict `response_format` (or `json_schema`) hit `.get()` first and
    escaped raw with `status: None` -- the same class one structural level up.
    """
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_openai_completions(json_data)
    assert expected_field in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "json_data,expected_field",
    [
        ({"model": "inspect", "text": "keep it short"}, "text"),
        ({"model": "inspect", "text": {"format": "json_schema"}}, "text.format"),
    ],
)
def test_openai_responses_non_object_container_is_rejected_not_raised(
    json_data: dict[str, Any], expected_field: str
):
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_openai_responses(json_data)
    assert expected_field in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


@pytest.mark.parametrize(
    "json_data,expected_field",
    [
        ({"model": "inspect", "thinking": "enabled"}, "thinking"),
        ({"model": "inspect", "output_config": "high"}, "output_config"),
        (
            {"model": "inspect", "output_config": {"format": "json"}},
            "output_config.format",
        ),
        ({"model": "inspect", "tool_choice": "auto"}, "tool_choice"),
    ],
)
def test_anthropic_non_object_container_is_rejected_not_raised(
    json_data: dict[str, Any], expected_field: str
):
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_anthropic(json_data)
    assert expected_field in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


def test_anthropic_null_containers_fall_back_to_defaults():
    """Explicit nulls mean "not set", not a 400 (matching the real API)."""
    config = generate_config_from_anthropic(
        {
            "model": "inspect",
            "thinking": None,
            "output_config": None,
            "tool_choice": None,
        }
    )
    assert config == GenerateConfig()


def test_validation_error_400_omits_empty_field_path():
    """No dangling separator for a top-level type failure.

    A top-level type failure has an empty `loc`; the 400 message must not
    render a double colon (`responseJsonSchema: : Input should be ...`).
    """
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_google({"responseJsonSchema": "x"})
    assert ": :" not in str(ex.value)
    assert "responseJsonSchema: Input should be" in str(ex.value)


@pytest.mark.parametrize("generation_config", ["json", ["json"], 5])
def test_google_non_object_generation_config_is_rejected_not_raised(
    generation_config: Any,
):
    with pytest.raises(BridgePolicyError) as ex:
        generate_config_from_google(generation_config)
    assert "generationConfig" in str(ex.value)
    assert provider_error_payload(ex.value)["status"] == 400


def test_google_null_generation_config_falls_back_to_defaults():
    """An explicit `generationConfig: null` means "no config", not a 400.

    `client_request_object` passes None through, so the extractor must treat
    it like an absent config rather than dereferencing it.
    """
    config = generate_config_from_google(None)
    assert config == GenerateConfig()


def test_google_openapi_schema_does_not_warn_on_gemini_keywords(_warn_once_messages):
    """Gemini's own `responseSchema` keywords must not trigger the warning.

    `nullable` and `propertyOrdering` are documented Gemini OpenAPI-style Schema
    keywords -- the google-genai SDK emits them for any Optional pydantic field --
    so warning that the request was weakened would misread routine requests.
    (The keywords are still dropped; that predates the 400 routing.)
    """
    config = generate_config_from_google(
        {
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING", "nullable": True, "example": "Ada"}
                },
                "propertyOrdering": ["name"],
            }
        }
    )
    assert config.response_schema is not None
    assert config.response_schema.json_schema.type == "object"
    assert _warn_once_messages == []


def test_google_openapi_schema_still_warns_on_shared_constraints(_warn_once_messages):
    """Constraints Gemini's dialect shares with JSON Schema still warn when dropped.

    `minItems`/`maxItems` are valid Gemini OpenAPI-style Schema keywords that
    Inspect does not model, so dropping them genuinely weakens the request --
    the dialect-keyword allowance must not silence that.
    """
    config = generate_config_from_google(
        {
            "responseSchema": {
                "type": "ARRAY",
                "items": {"type": "STRING", "nullable": True},
                "minItems": 1,
            }
        }
    )
    assert config.response_schema is not None
    assert len(_warn_once_messages) == 1
    assert "responseSchema" in _warn_once_messages[0]
    assert "minItems" in _warn_once_messages[0]
    assert "nullable" not in _warn_once_messages[0]


def test_google_json_schema_still_warns_on_dropped_keywords(_warn_once_messages):
    config = generate_config_from_google(
        {
            "responseJsonSchema": {
                "type": "object",
                "properties": {"a": {"$ref": "#/$defs/A"}},
                "$defs": {"A": {"type": "string"}},
            }
        }
    )
    assert config.response_schema is not None
    assert len(_warn_once_messages) == 1
    assert "responseJsonSchema" in _warn_once_messages[0]
    assert "$ref" in _warn_once_messages[0]


def test_openai_completions_schema_warning_names_dialect_field(_warn_once_messages):
    """The dropped-keyword warning must name the OpenAI request field.

    Pydantic-generated schemas (`$defs`/`$ref`) are most common on OpenAI
    structured-output clients, so the diagnosability the warning provides on the
    Anthropic path matters at least as much here.
    """
    config = generate_config_from_openai_completions(
        {
            "model": "inspect",
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "n",
                    "schema": {
                        "type": "object",
                        "properties": {"a": {"$ref": "#/$defs/A"}},
                        "$defs": {"A": {"type": "string"}},
                    },
                },
            },
        }
    )
    assert config.response_schema is not None
    assert len(_warn_once_messages) == 1
    assert "response_format.json_schema.schema" in _warn_once_messages[0]
    assert "$ref" in _warn_once_messages[0]
