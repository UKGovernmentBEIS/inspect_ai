"""Reasoning round trips through the LiteLLM proxy.

The proxy translates requests and responses in both directions, so a correct
request from Inspect does not show that the upstream model got its reasoning
back. These tests compare what the upstream provider returned on one turn with
what LiteLLM sent it on the next (see `test_helpers.litellm_proxy.artifacts`).
"""

import copy
import os
import uuid
from collections.abc import Callable, Iterator
from typing import Any, Literal, NamedTuple

import pytest
from test_helpers.litellm_proxy.artifacts import (
    GEMINI_PLACEHOLDER_SIGNATURE,
    ReplayError,
    check_anthropic_replay,
    check_bedrock_converse_replay,
    check_gemini_replay,
    check_openai_responses_replay,
    check_reasoning_content_replay,
    check_xai_replay,
)
from test_helpers.litellm_proxy.proxy import (
    CALL_ID_HEADER,
    LiteLLMProxy,
    UpstreamExchange,
    isolate_model_info,
    run_litellm_proxy,
    shared_litellm_proxy,
    skip_if_no_litellm_proxy,
    upstream_exchange,
)
from test_helpers.litellm_proxy.stubs import (
    FakeUpstream,
    anthropic_response,
    bedrock_converse_response,
    fake_upstream,
    gemini_response,
    openai_responses_response,
    reasoning_content_chat_response,
)
from test_helpers.utils import skip_if_no_openai_package

from inspect_ai._util.content import ContentToolUse
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelOutput,
    StopReason,
    execute_tools,
    get_model,
)
from inspect_ai.model._providers import litellm_proxy as litellm_proxy_module
from inspect_ai.model._providers.litellm_proxy import LiteLLMProxyAPI
from inspect_ai.tool import (
    Tool,
    ToolChoice,
    ToolDef,
    ToolFunction,
    code_execution,
    computer,
    tool,
    web_search,
)


@pytest.fixture(autouse=True)
def isolated_model_info(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_model_info(monkeypatch)


# Checker unit tests: hand-built payloads in each provider's wire format ------

ANTHROPIC_RESPONSE: dict[str, Any] = {
    "content": [
        {"type": "thinking", "thinking": "Need the weather.", "signature": "sig-1"},
        {"type": "redacted_thinking", "data": "opaque-1"},
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}},
    ]
}

ANTHROPIC_NEXT_REQUEST: dict[str, Any] = {
    "messages": [
        {"role": "user", "content": "Weather?"},
        {"role": "assistant", "content": copy.deepcopy(ANTHROPIC_RESPONSE["content"])},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "Sunny"}
            ],
        },
    ]
}


def test_anthropic_replay_passes_when_unchanged() -> None:
    assert check_anthropic_replay(ANTHROPIC_RESPONSE, ANTHROPIC_NEXT_REQUEST) == 2


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda c: c.pop(0), id="dropped-thinking"),
        pytest.param(lambda c: c.pop(1), id="dropped-redacted"),
        pytest.param(lambda c: c[0].update(signature="other"), id="altered-signature"),
        pytest.param(lambda c: c.insert(0, c.pop(1)), id="reordered"),
        pytest.param(lambda c: c.append(c.pop(0)), id="after-tool-use"),
    ],
)
def test_anthropic_replay_detects_loss(mutate: Any) -> None:
    request = copy.deepcopy(ANTHROPIC_NEXT_REQUEST)
    mutate(request["messages"][1]["content"])
    with pytest.raises(ReplayError):
        check_anthropic_replay(ANTHROPIC_RESPONSE, request)


GEMINI_RESPONSE: dict[str, Any] = {
    "candidates": [
        {
            "content": {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": "get_weather",
                            "args": {"city": "Paris"},
                        },
                        "thoughtSignature": "gsig-1",
                    },
                    {"functionCall": {"name": "get_weather", "args": {"city": "Rome"}}},
                ],
            }
        }
    ]
}

GEMINI_NEXT_REQUEST: dict[str, Any] = {
    "contents": [
        {"role": "user", "parts": [{"text": "Weather in Paris and Rome?"}]},
        copy.deepcopy(GEMINI_RESPONSE["candidates"][0]["content"]),
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "get_weather",
                        "response": {"content": "Sunny"},
                    }
                }
            ],
        },
    ]
}


def test_gemini_replay_passes_when_unchanged() -> None:
    assert check_gemini_replay(GEMINI_RESPONSE, GEMINI_NEXT_REQUEST) == 1


def test_gemini_replay_accepts_snake_case_function_calls() -> None:
    request = copy.deepcopy(GEMINI_NEXT_REQUEST)
    for part in request["contents"][1]["parts"]:
        part["function_call"] = part.pop("functionCall")
    assert check_gemini_replay(GEMINI_RESPONSE, request) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda p: p[0].pop("thoughtSignature"), id="dropped"),
        pytest.param(
            lambda p: p[0].update(thoughtSignature=GEMINI_PLACEHOLDER_SIGNATURE),
            id="placeholder",
        ),
        pytest.param(
            lambda p: p[1].update(thoughtSignature=p[0].pop("thoughtSignature")),
            id="moved-to-other-call",
        ),
    ],
)
def test_gemini_replay_detects_loss(mutate: Any) -> None:
    request = copy.deepcopy(GEMINI_NEXT_REQUEST)
    mutate(request["contents"][1]["parts"])
    with pytest.raises(ReplayError):
        check_gemini_replay(GEMINI_RESPONSE, request)


OPENAI_RESPONSE: dict[str, Any] = {
    "output": [
        {
            "type": "reasoning",
            "id": "rs_1",
            "encrypted_content": "enc-1",
            "summary": [],
        },
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_weather",
            "arguments": "{}",
        },
    ]
}

OPENAI_NEXT_REQUEST: dict[str, Any] = {
    "input": [
        {"role": "user", "content": "Weather?"},
        {
            "type": "reasoning",
            "id": "rs_1",
            "encrypted_content": "enc-1",
            "summary": [],
        },
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_weather",
            "arguments": "{}",
        },
        {"type": "function_call_output", "call_id": "call_1", "output": "Sunny"},
    ]
}


def test_openai_responses_replay_passes_when_unchanged() -> None:
    assert check_openai_responses_replay(OPENAI_RESPONSE, OPENAI_NEXT_REQUEST) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda items: items.pop(1), id="dropped"),
        pytest.param(
            lambda items: items[1].update(encrypted_content="x"), id="altered"
        ),
        pytest.param(lambda items: items.insert(3, items.pop(1)), id="after-call"),
    ],
)
def test_openai_responses_replay_detects_loss(mutate: Any) -> None:
    request = copy.deepcopy(OPENAI_NEXT_REQUEST)
    mutate(request["input"])
    with pytest.raises(ReplayError):
        check_openai_responses_replay(OPENAI_RESPONSE, request)


BEDROCK_RESPONSE: dict[str, Any] = {
    "output": {
        "message": {
            "role": "assistant",
            "content": [
                {
                    "reasoningContent": {
                        "reasoningText": {"text": "Hmm.", "signature": "bsig"}
                    }
                },
                {"reasoningContent": {"redactedContent": "b3BhcXVl"}},
                {
                    "toolUse": {
                        "toolUseId": "tooluse_1",
                        "name": "get_weather",
                        "input": {},
                    }
                },
            ],
        }
    }
}

BEDROCK_NEXT_REQUEST: dict[str, Any] = {
    "messages": [
        {"role": "user", "content": [{"text": "Weather?"}]},
        copy.deepcopy(BEDROCK_RESPONSE["output"]["message"]),
        {
            "role": "user",
            "content": [
                {
                    "toolResult": {
                        "toolUseId": "tooluse_1",
                        "content": [{"text": "Sunny"}],
                    }
                }
            ],
        },
    ]
}


def test_bedrock_replay_passes_when_unchanged() -> None:
    assert check_bedrock_converse_replay(BEDROCK_RESPONSE, BEDROCK_NEXT_REQUEST) == 2


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda c: c.pop(0), id="dropped"),
        pytest.param(
            lambda c: c[0]["reasoningContent"]["reasoningText"].update(signature="x"),
            id="altered",
        ),
        pytest.param(lambda c: c.append(c.pop(0)), id="after-tool-use"),
    ],
)
def test_bedrock_replay_detects_loss(mutate: Any) -> None:
    request = copy.deepcopy(BEDROCK_NEXT_REQUEST)
    mutate(request["messages"][1]["content"])
    with pytest.raises(ReplayError):
        check_bedrock_converse_replay(BEDROCK_RESPONSE, request)


REASONING_CONTENT_RESPONSE: dict[str, Any] = {
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": None,
                "reasoning_content": "The user wants the weather.",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": "{}"},
                    }
                ],
            }
        }
    ]
}

REASONING_CONTENT_NEXT_REQUEST: dict[str, Any] = {
    "messages": [
        {"role": "user", "content": "Weather?"},
        copy.deepcopy(REASONING_CONTENT_RESPONSE["choices"][0]["message"]),
        {"role": "tool", "tool_call_id": "call_1", "content": "Sunny"},
    ]
}


def test_reasoning_content_replay_passes_when_unchanged() -> None:
    assert (
        check_reasoning_content_replay(
            REASONING_CONTENT_RESPONSE, REASONING_CONTENT_NEXT_REQUEST
        )
        == 1
    )


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda m: m.pop("reasoning_content"), id="dropped"),
        pytest.param(lambda m: m.update(reasoning_content="other"), id="altered"),
    ],
)
def test_reasoning_content_replay_detects_loss(mutate: Any) -> None:
    request = copy.deepcopy(REASONING_CONTENT_NEXT_REQUEST)
    mutate(request["messages"][1])
    with pytest.raises(ReplayError):
        check_reasoning_content_replay(REASONING_CONTENT_RESPONSE, request)


# Proxy round trips against fake upstreams ----------------------------------


@tool
def get_weather() -> Tool:
    async def execute(city: str) -> str:
        """Get the current weather for a city.

        Args:
            city: Name of the city.
        """
        return f"It is sunny in {city}."

    return execute


class ProxyTurns(NamedTuple):
    first: UpstreamExchange
    second: UpstreamExchange
    first_output: ModelOutput


async def _generate(
    proxy: LiteLLMProxy, model: Model, messages: list[ChatMessage], **kwargs: Any
) -> tuple[ModelOutput, UpstreamExchange]:
    assert proxy.capture_dir is not None
    call_id = f"inspect-{uuid.uuid4().hex}"
    output = await model.generate(
        messages,
        config=GenerateConfig(extra_headers={CALL_ID_HEADER: call_id}),
        **kwargs,
    )
    return output, upstream_exchange(proxy.capture_dir, call_id)


# Prompts that need real deduction, so models with adaptive reasoning (Claude 5,
# GPT-6) reason before answering rather than skipping it.
TOOL_PROMPT = (
    "Ana, Ben, Cleo and Dev each live in a different one of Oslo, Lisbon, "
    "Budapest and Quito. The person in Quito has a name one letter shorter than "
    "the person in Lisbon. Ben's city name is longer than Ana's. Dev does not "
    "live in a city containing the letter 'o'. Work out who lives where, then "
    "use the tool to get the weather in Ana's city and in Ben's city."
)
TEXT_PROMPT = (
    "Five runners (P, Q, R, S, T) finished a race with no ties. Q finished "
    "directly after P. R finished before S but after T. P did not finish first "
    "and S did not finish last. What was the finishing "
    "order? Answer with the order only."
)
TEXT_FOLLOW_UP = "Who finished directly before R?"

# Makes Claude return redacted thinking (documented by Anthropic for testing)
REDACTED_THINKING_TRIGGER = "ANTHROPIC_MAGIC_STRING_TRIGGER_REDACTED_THINKING_46C9A13E193C177646C7398A98432ECCCE4C1253D5E2D82641AC0E52CC2876CB"

TOOL_CALL_ATTEMPTS = 3


async def run_tool_loop(
    proxy: LiteLLMProxy, model: Model, prompt: str = TOOL_PROMPT
) -> ProxyTurns:
    """Generate, run the requested tools, generate again.

    A live model can answer in text without calling the tool, which leaves no
    tool loop to test, so the first turn is sampled up to `TOOL_CALL_ATTEMPTS`
    times. The proxy provider returns some provider rejections as outputs
    (`litellm_error_model_output`), which are not sampled again.
    """
    tools = [get_weather()]
    messages: list[ChatMessage] = [ChatMessageUser(content=prompt)]
    first_output, first = await _generate(proxy, model, messages, tools=tools)
    attempts = 1
    while (
        not first_output.message.tool_calls
        and first_output.stop_reason not in ("content_filter", "model_length")
        and attempts < TOOL_CALL_ATTEMPTS
    ):
        first_output, first = await _generate(proxy, model, messages, tools=tools)
        attempts += 1
    if not first_output.message.tool_calls:
        pytest.fail(
            f"no tool call after {attempts} attempt(s), "
            f"stop reason {first_output.stop_reason}: {first_output.message.text!r}"
        )
    messages.append(first_output.message)
    tool_messages, _ = await execute_tools(messages, tools)
    messages.extend(tool_messages)
    _, second = await _generate(proxy, model, messages, tools=tools)
    return ProxyTurns(first=first, second=second, first_output=first_output)


async def run_text_turns(proxy: LiteLLMProxy, model: Model) -> ProxyTurns:
    """Generate, add a user follow-up, generate again."""
    messages: list[ChatMessage] = [ChatMessageUser(content=TEXT_PROMPT)]
    first_output, first = await _generate(proxy, model, messages)
    messages += [first_output.message, ChatMessageUser(content=TEXT_FOLLOW_UP)]
    _, second = await _generate(proxy, model, messages)
    return ProxyTurns(first=first, second=second, first_output=first_output)


SCENARIOS = {"tool_loop": run_tool_loop, "text": run_text_turns}


class ScriptedRequest(NamedTuple):
    messages: list[ChatMessage]
    tools: list[Tool]


def _script_turns(
    monkeypatch: pytest.MonkeyPatch, outputs: list[ModelOutput | Exception]
) -> list[ScriptedRequest]:
    """Replace `_generate` with scripted outputs and record its requests.

    The exchange returned for each request holds the request's index.
    """
    requests: list[ScriptedRequest] = []

    async def scripted_generate(
        proxy: LiteLLMProxy,
        model: Model,
        messages: list[ChatMessage],
        tools: list[Tool],
    ) -> tuple[ModelOutput, UpstreamExchange]:
        index = len(requests)
        requests.append(ScriptedRequest(list(messages), tools))
        output = outputs[index]
        if isinstance(output, Exception):
            raise output
        return output, UpstreamExchange(url=None, request=index, response=None)

    monkeypatch.setitem(globals(), "_generate", scripted_generate)
    return requests


UNUSED_PROXY = LiteLLMProxy(base_url="", api_key="", capture_dir=None)


def _text_output(text: str, stop_reason: StopReason = "stop") -> ModelOutput:
    return ModelOutput.from_content("mockllm/model", text, stop_reason=stop_reason)


def _call_output() -> ModelOutput:
    return ModelOutput.for_tool_call(
        "mockllm/model", "get_weather", {"city": "Oslo"}, tool_call_id="call_1"
    )


@pytest.mark.parametrize("text_turns", range(TOOL_CALL_ATTEMPTS))
async def test_tool_loop_resamples_until_the_tool_is_called(
    monkeypatch: pytest.MonkeyPatch, text_turns: int
) -> None:
    call = _call_output()
    texts = [_text_output(f"text {i}") for i in range(text_turns)]
    requests = _script_turns(monkeypatch, [*texts, call, _text_output("Sunny.")])

    turns = await run_redacted_tool_loop(UNUSED_PROXY, get_model("mockllm/model"))

    assert turns.first_output is call
    assert (turns.first.request, turns.second.request) == (text_turns, text_turns + 1)
    *samples, replay = requests
    assert len(samples) == text_turns + 1
    for sample in samples:
        assert [m.role for m in sample.messages] == ["user"]
        assert REDACTED_THINKING_TRIGGER in sample.messages[0].text
        assert [ToolDef(t).name for t in sample.tools] == ["get_weather"]
    _, assistant, result = replay.messages
    assert assistant is call.message
    assert isinstance(result, ChatMessageTool)
    assert result.tool_call_id == "call_1"
    assert result.text == "It is sunny in Oslo."


async def test_tool_loop_fails_when_the_tool_is_never_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _script_turns(
        monkeypatch, [_text_output(f"text {i}") for i in (1, 2, 3, 4)]
    )
    with pytest.raises(pytest.fail.Exception, match="after 3 attempt.*'text 3'"):
        await run_tool_loop(UNUSED_PROXY, get_model("mockllm/model"))
    assert len(requests) == 3


@pytest.mark.parametrize("stop_reason", ["content_filter", "model_length"])
@pytest.mark.parametrize("text_turns", [0, 1])
async def test_tool_loop_does_not_resample_a_provider_rejection(
    monkeypatch: pytest.MonkeyPatch, stop_reason: StopReason, text_turns: int
) -> None:
    rejection = _text_output("rejected by the provider", stop_reason)
    texts = [_text_output("text")] * text_turns
    requests = _script_turns(monkeypatch, [*texts, rejection, _call_output()])
    with pytest.raises(
        pytest.fail.Exception, match=f"{stop_reason}: 'rejected by the provider'"
    ):
        await run_tool_loop(UNUSED_PROXY, get_model("mockllm/model"))
    assert len(requests) == text_turns + 1


async def test_tool_loop_does_not_retry_a_failed_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _script_turns(
        monkeypatch,
        [_text_output("text"), _call_output(), RuntimeError("replay rejected")],
    )
    with pytest.raises(RuntimeError, match="replay rejected"):
        await run_tool_loop(UNUSED_PROXY, get_model("mockllm/model"))
    assert len(requests) == 3


class FakeProvider(NamedTuple):
    name: str
    litellm_params: Callable[[str], dict[str, Any]]
    """Deployment params, given the fake upstream's base URL."""

    served: Callable[[dict[str, Any]], dict[str, Any]]
    """The response the fake served for an upstream request."""

    check: Callable[[dict[str, Any], dict[str, Any]], int]
    responses_api: tuple[bool, ...] = (False, True)
    stream: tuple[bool, ...] = (False, True)


FAKE_PROVIDERS = [
    FakeProvider(
        name="anthropic",
        litellm_params=lambda url: {
            "model": "anthropic/claude-sonnet-4-5",
            "api_base": url,
            "api_key": "fake",
        },
        served=anthropic_response,
        check=check_anthropic_replay,
    ),
    FakeProvider(
        name="gemini",
        litellm_params=lambda url: {
            "model": "gemini/gemini-3-pro-preview",
            "api_base": f"{url}/v1beta",
            "api_key": "fake",
        },
        served=gemini_response,
        check=check_gemini_replay,
    ),
    # OpenAI upstreams only ever carry reasoning on the Responses API
    FakeProvider(
        name="openai",
        litellm_params=lambda url: {
            "model": "openai/gpt-5",
            "api_base": f"{url}/v1",
            "api_key": "fake",
        },
        served=openai_responses_response,
        check=check_openai_responses_replay,
        responses_api=(True,),
    ),
    # an open model behind a provider LiteLLM bridges from Responses to chat
    FakeProvider(
        name="deepseek",
        litellm_params=lambda url: {
            "model": "deepseek/deepseek-reasoner",
            "api_base": f"{url}/v1",
            "api_key": "fake",
        },
        served=reasoning_content_chat_response,
        check=check_reasoning_content_replay,
    ),
    # LiteLLM passes both APIs to xAI unconverted
    FakeProvider(
        name="xai",
        litellm_params=lambda url: {
            "model": "xai/grok-4.7",
            "api_base": f"{url}/v1",
            "api_key": "fake",
        },
        served=lambda request: (
            openai_responses_response(request)
            if "input" in request
            else reasoning_content_chat_response(request)
        ),
        check=check_xai_replay,
    ),
    # Meta returns reasoning only on the Responses API, which LiteLLM passes
    # through unconverted
    FakeProvider(
        name="meta",
        litellm_params=lambda url: {
            "model": "meta/muse-wonder-1.0",
            "api_base": f"{url}/v1",
            "api_key": "fake",
        },
        served=openai_responses_response,
        check=check_openai_responses_replay,
        responses_api=(True,),
    ),
    # the fake speaks Converse JSON only, not the eventstream encoding
    FakeProvider(
        name="bedrock",
        litellm_params=lambda url: {
            "model": "bedrock/converse/anthropic.claude-sonnet-4-5-20250929-v1:0",
            "api_base": url,
            "aws_access_key_id": "fake",
            "aws_secret_access_key": "fake",
            "aws_region_name": "us-east-1",
        },
        served=bedrock_converse_response,
        check=check_bedrock_converse_replay,
        stream=(False,),
    ),
]


class FakeProxy(NamedTuple):
    proxy: LiteLLMProxy
    upstream: FakeUpstream


@pytest.fixture(scope="module")
def fake_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[FakeProxy]:
    with fake_upstream() as upstream:
        config = {
            "model_list": [
                {
                    "model_name": f"fake-{provider.name}",
                    "litellm_params": provider.litellm_params(upstream.docker_url),
                }
                for provider in FAKE_PROVIDERS
            ]
            + [
                # an OpenAI model the Responses API default doesn't cover
                {
                    "model_name": "fake-openai-chat",
                    "litellm_params": {
                        "model": "openai/gpt-4.1",
                        "api_base": f"{upstream.docker_url}/v1",
                        "api_key": "fake",
                    },
                }
            ]
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-fake"), config, capture=True
        ) as proxy:
            yield FakeProxy(proxy=proxy, upstream=upstream)


def proxy_model(
    proxy: LiteLLMProxy,
    alias: str,
    reasoning_effort: Literal["medium", "high"] = "medium",
    **model_args: Any,
) -> Model:
    return get_model(
        f"litellm-proxy/{alias}",
        base_url=proxy.base_url,
        api_key=proxy.api_key,
        config=GenerateConfig(max_retries=0, reasoning_effort=reasoning_effort),
        **model_args,
    )


def without_nulls(value: Any) -> Any:
    """Drop null-valued keys (the OpenAI SDK adds them when re-serializing)."""
    if isinstance(value, dict):
        return {k: without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [without_nulls(v) for v in value]
    return value


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_capture_records_exact_upstream_traffic(fake_proxy: FakeProxy) -> None:
    # LiteLLM records no response body for streamed calls
    turns = await run_tool_loop(
        fake_proxy.proxy,
        proxy_model(fake_proxy.proxy, "fake-deepseek", stream=False),
    )
    received = [r.body for r in fake_proxy.upstream.requests]
    assert turns.first.request in received
    assert turns.second.request in received
    assert turns.first.response is not None
    assert without_nulls(turns.first.response) == without_nulls(
        reasoning_content_chat_response(turns.first.request)
    )


class Gap(NamedTuple):
    reason: str
    raises: type[BaseException] | tuple[type[BaseException], ...]


def known_gap(
    family: str,
    responses_api: bool,
    scenario: str,
    *,
    redacted: bool,
    checked: bool,
    text_with_tools: bool,
) -> Gap | None:
    """How a round trip is known to fail through LiteLLM (None if it should pass).

    Each gap is a LiteLLM conversion bug, kept as an xfail so a LiteLLM fix
    shows up as an unexpected pass.

    Args:
        family: Provider wire format (a `FakeProvider` name).
        responses_api: Inspect uses the Responses API.
        scenario: `tool_loop` or `text`.
        redacted: The provider returns redacted thinking.
        checked: Replayed reasoning is compared with the response (live
            streaming runs only check that the provider accepts the turn).
        text_with_tools: The model may write text before its tool calls and
            then signs the text part rather than the call (Gemini 2.5 does,
            Gemini 3 signs the call).
    """
    if family == "bedrock" and redacted:
        # when redacted blocks sit between signed ones, Bedrock also rejects
        # the turn, so this shows up without a checked response too
        return Gap(
            "LiteLLM #43009: redacted_thinking is not converted to Bedrock "
            "redactedContent",
            (ReplayError, RuntimeError),
        )
    if not checked:
        return None
    if family == "gemini" and responses_api and (scenario == "text" or text_with_tools):
        return Gap(
            "LiteLLM #43011: the Responses bridge drops thought signatures on text "
            "parts",
            ReplayError,
        )
    return None


def _matrix_param(
    provider: FakeProvider, responses_api: bool, stream: bool, scenario: str
) -> Any:
    # the fakes return redacted thinking for Claude and always serve a
    # response that can be checked, streaming or not
    gap = known_gap(
        provider.name,
        responses_api,
        scenario,
        redacted=True,
        checked=True,
        text_with_tools=False,
    )
    return pytest.param(
        provider,
        responses_api,
        stream,
        scenario,
        id=f"{provider.name}-{'responses' if responses_api else 'chat'}"
        f"-{'stream' if stream else 'nostream'}-{scenario}",
        marks=[pytest.mark.xfail(strict=True, reason=gap.reason, raises=gap.raises)]
        if gap
        else [],
    )


MATRIX = [
    _matrix_param(provider, responses_api, stream, scenario)
    for provider in FAKE_PROVIDERS
    for responses_api in provider.responses_api
    for stream in provider.stream
    for scenario in SCENARIOS
]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("provider,responses_api,stream,scenario", MATRIX)
async def test_reasoning_round_trip(
    fake_proxy: FakeProxy,
    provider: FakeProvider,
    responses_api: bool,
    stream: bool,
    scenario: str,
) -> None:
    model = proxy_model(
        fake_proxy.proxy,
        f"fake-{provider.name}",
        responses_api=responses_api,
        stream=stream,
    )
    turns = await SCENARIOS[scenario](fake_proxy.proxy, model)
    served = provider.served(turns.first.request)
    assert provider.check(served, turns.second.request) > 0


# Responses API default for OpenAI upstreams ---------------------------------


@pytest.fixture
def fake_openai_api_base(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat the fake upstream as OpenAI's API (the default requires it)."""
    monkeypatch.setattr(
        litellm_proxy_module, "is_openai_api_base", lambda api_base: True
    )


def _default_model(proxy: LiteLLMProxy, alias: str, **model_args: Any) -> Model:
    # no responses_api arg, and model info fetched (the default needs the route)
    return proxy_model(
        proxy, alias, require_model_info=False, memoize=False, **model_args
    )


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [None, False], ids=["default-stream", "nostream"])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_responses_default_round_trip(
    fake_proxy: FakeProxy,
    fake_openai_api_base: None,
    stream: bool | None,
    scenario: str,
) -> None:
    model_args = {} if stream is None else {"stream": stream}
    model = _default_model(fake_proxy.proxy, "fake-openai", **model_args)
    assert isinstance(model.api, LiteLLMProxyAPI)
    assert model.api.responses_api is True
    turns = await SCENARIOS[scenario](fake_proxy.proxy, model)
    for exchange in (turns.first, turns.second):
        assert exchange.url is not None and exchange.url.endswith("/responses")
        assert "input" in exchange.request and "messages" not in exchange.request
        # stateless: reasoning travels as encrypted content, so any key or
        # deployment behind the proxy can serve the next turn
        assert exchange.request.get("store") is False
        assert "reasoning.encrypted_content" in exchange.request.get("include", [])
        assert bool(exchange.request.get("stream")) is (stream is None)
    served = openai_responses_response(turns.first.request)
    assert check_openai_responses_replay(served, turns.second.request) > 0
    # OpenAI rejects reasoning input items with content
    for item in turns.second.request["input"]:
        if isinstance(item, dict) and item.get("type") == "reasoning":
            assert not item.get("content"), item


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_responses_default_hosted_tools_as_functions(
    fake_proxy: FakeProxy, fake_openai_api_base: None
) -> None:
    model = _default_model(fake_proxy.proxy, "fake-openai")
    _, exchange = await _generate(
        fake_proxy.proxy,
        model,
        [ChatMessageUser(content=TOOL_PROMPT)],
        tools=[get_weather(), computer(), code_execution()],
    )
    types = {
        tool.get("name", tool["type"]): tool["type"]
        for tool in exchange.request["tools"]
    }
    assert types == {
        "get_weather": "function",
        "computer": "function",
        "code_execution": "function",
    }
    # computer() is not OpenAI's computer tool, so the request stays stateless
    assert exchange.request.get("store") is False


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_chat_default_for_other_openai_models(
    fake_proxy: FakeProxy, fake_openai_api_base: None
) -> None:
    model = _default_model(fake_proxy.proxy, "fake-openai-chat")
    assert isinstance(model.api, LiteLLMProxyAPI)
    assert not model.api.responses_api
    turns = await run_text_turns(fake_proxy.proxy, model)
    # LiteLLM records only the api_base as the URL for chat calls
    assert "messages" in turns.first.request
    assert "input" not in turns.first.request


# Live round trips against real providers -----------------------------------
#
# Same checks through a proxy with real deployments. LiteLLM keeps no raw
# streamed responses, so streaming runs only check that the provider accepts
# the replayed turn (a provider that validates reasoning rejects a lossy one).


async def run_redacted_tool_loop(proxy: LiteLLMProxy, model: Model) -> ProxyTurns:
    return await run_tool_loop(
        proxy, model, f"{REDACTED_THINKING_TRIGGER} {TOOL_PROMPT}"
    )


LIVE_SCENARIOS = SCENARIOS | {"redacted_tool_loop": run_redacted_tool_loop}


class LiveProvider(NamedTuple):
    name: str
    family: str
    """Fake provider whose wire format and known gaps apply."""

    env: tuple[str, ...]
    """Environment variables required to run (and passed to the proxy)."""

    litellm_params: dict[str, Any]
    check: Callable[[dict[str, Any], dict[str, Any]], int]
    responses_api: tuple[bool, ...] = (False, True)
    stream: tuple[bool, ...] = (False, True)
    scenarios: tuple[str, ...] = ("tool_loop", "text")
    gap: Gap | None = None
    """A failure specific to this deployment, for every case."""

    text_with_tools: bool = False
    """The model signs text it writes before its tool calls, not the calls."""


AWS_ENV = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION")

LIVE_PROVIDERS = [
    LiveProvider(
        name="claude-sonnet-4-6",
        family="anthropic",
        env=("ANTHROPIC_API_KEY",),
        litellm_params={
            "model": "anthropic/claude-sonnet-4-6",
            "api_key": "os.environ/ANTHROPIC_API_KEY",
        },
        check=check_anthropic_replay,
        scenarios=("tool_loop", "text", "redacted_tool_loop"),
    ),
    LiveProvider(
        name="claude-opus-5-5",
        family="anthropic",
        env=("ANTHROPIC_API_KEY",),
        litellm_params={
            "model": "anthropic/claude-opus-5-5",
            "api_key": "os.environ/ANTHROPIC_API_KEY",
        },
        check=check_anthropic_replay,
    ),
    LiveProvider(
        name="gemini-3-flash",
        family="gemini",
        env=("GOOGLE_API_KEY",),
        litellm_params={
            "model": "gemini/gemini-3-flash-preview",
            "api_key": "os.environ/GOOGLE_API_KEY",
        },
        check=check_gemini_replay,
    ),
    LiveProvider(
        name="gemini-2.5-flash",
        family="gemini",
        env=("GOOGLE_API_KEY",),
        litellm_params={
            "model": "gemini/gemini-2.5-flash",
            "api_key": "os.environ/GOOGLE_API_KEY",
        },
        check=check_gemini_replay,
        text_with_tools=True,
    ),
    LiveProvider(
        name="bedrock-claude-sonnet-4-5",
        family="bedrock",
        env=("ENABLE_BEDROCK_TESTS", *AWS_ENV),
        litellm_params={
            "model": "bedrock/converse/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "aws_access_key_id": "os.environ/AWS_ACCESS_KEY_ID",
            "aws_secret_access_key": "os.environ/AWS_SECRET_ACCESS_KEY",
            "aws_region_name": "os.environ/AWS_DEFAULT_REGION",
        },
        check=check_bedrock_converse_replay,
        scenarios=("tool_loop", "text", "redacted_tool_loop"),
    ),
    LiveProvider(
        name="claude-sonnet-5",
        family="anthropic",
        env=("ANTHROPIC_API_KEY",),
        litellm_params={
            "model": "anthropic/claude-sonnet-5",
            "api_key": "os.environ/ANTHROPIC_API_KEY",
        },
        check=check_anthropic_replay,
        scenarios=("tool_loop", "text", "redacted_tool_loop"),
    ),
    LiveProvider(
        name="claude-fable-5-1",
        family="anthropic",
        env=("ANTHROPIC_API_KEY",),
        litellm_params={
            "model": "anthropic/claude-fable-5-1",
            "api_key": "os.environ/ANTHROPIC_API_KEY",
        },
        check=check_anthropic_replay,
    ),
    LiveProvider(
        name="gemini-3.1-pro",
        family="gemini",
        env=("GOOGLE_API_KEY",),
        litellm_params={
            "model": "gemini/gemini-3.1-pro-preview",
            "api_key": "os.environ/GOOGLE_API_KEY",
        },
        check=check_gemini_replay,
    ),
    LiveProvider(
        name="gemini-3.5-flash",
        family="gemini",
        env=("GOOGLE_API_KEY",),
        litellm_params={
            "model": "gemini/gemini-3.5-flash",
            "api_key": "os.environ/GOOGLE_API_KEY",
        },
        check=check_gemini_replay,
    ),
    LiveProvider(
        name="gpt-6-astra",
        family="openai",
        env=("OPENAI_API_KEY",),
        litellm_params={
            "model": "openai/gpt-6-astra",
            "api_key": "os.environ/OPENAI_API_KEY",
        },
        check=check_openai_responses_replay,
        responses_api=(True,),
    ),
    LiveProvider(
        name="gpt-5.5",
        family="openai",
        env=("OPENAI_API_KEY",),
        litellm_params={
            "model": "openai/gpt-5.5",
            "api_key": "os.environ/OPENAI_API_KEY",
        },
        check=check_openai_responses_replay,
        responses_api=(True,),
    ),
    LiveProvider(
        name="kimi-k2.6",
        family="deepseek",
        env=("MOONSHOT_API_KEY",),
        litellm_params={
            "model": "moonshot/kimi-k2.6",
            "api_key": "os.environ/MOONSHOT_API_KEY",
        },
        check=check_reasoning_content_replay,
    ),
    LiveProvider(
        name="together-deepseek-v4.1-flash",
        family="deepseek",
        env=("TOGETHER_API_KEY",),
        litellm_params={
            "model": "together_ai/deepseek-ai/DeepSeek-V4.1-Flash",
            "api_key": "os.environ/TOGETHER_API_KEY",
        },
        # LiteLLM rejects reasoning_effort for this model; the provider drops
        # it and retries (see "Reasoning effort" in design/litellm-proxy.md)
        check=check_reasoning_content_replay,
    ),
    LiveProvider(
        name="together-gpt-oss-120b",
        family="deepseek",
        env=("TOGETHER_API_KEY",),
        litellm_params={
            "model": "together_ai/openai/gpt-oss-120b",
            "api_key": "os.environ/TOGETHER_API_KEY",
        },
        check=check_reasoning_content_replay,
    ),
    LiveProvider(
        name="grok-4.7",
        family="grok",
        env=("GROK_API_KEY",),
        litellm_params={
            "model": "xai/grok-4.7",
            "api_key": "os.environ/GROK_API_KEY",
        },
        check=check_xai_replay,
    ),
    # chat returns no reasoning, so there is nothing to replay
    LiveProvider(
        name="muse-wonder-1.0",
        family="meta",
        env=("META_API_KEY",),
        litellm_params={
            "model": "meta/muse-wonder-1.0",
            "api_key": "os.environ/META_API_KEY",
        },
        check=check_openai_responses_replay,
        responses_api=(True,),
    ),
]


LIVE_GEMINI_EFFORT_ONLY = [
    # thinking-only, and a Flash that rejects minimal thinking
    ("gemini-2.5-pro", "gemini/gemini-2.5-pro"),
    ("gemini-3.8-flash", "gemini/gemini-3.8-flash"),
]
"""Gemini models served only for the reasoning effort test."""


def _env_available(names: tuple[str, ...]) -> bool:
    return all(os.environ.get(name) for name in names)


@pytest.fixture(scope="module")
def live_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiteLLMProxy]:
    available = [p for p in LIVE_PROVIDERS if _env_available(p.env)]
    config = {
        "model_list": [
            {"model_name": f"live-{p.name}", "litellm_params": p.litellm_params}
            for p in available
        ]
        + [
            {
                "model_name": f"live-{name}",
                "litellm_params": {
                    "model": model,
                    "api_key": "os.environ/GOOGLE_API_KEY",
                },
            }
            for name, model in LIVE_GEMINI_EFFORT_ONLY
            if _env_available(("GOOGLE_API_KEY",))
        ]
    }
    env_vars = sorted({name for p in available for name in p.env})
    # an xdist worker's temp directory is inside the run's, which the workers share
    run_dir = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        run_dir = run_dir.parent
    with shared_litellm_proxy(
        run_dir / "litellm-live", config, env_vars=env_vars
    ) as proxy:
        yield proxy


def _live_param(
    provider: LiveProvider, responses_api: bool, stream: bool, scenario: str
) -> Any:
    gap = provider.gap or known_gap(
        provider.family,
        responses_api,
        "tool_loop" if scenario == "redacted_tool_loop" else scenario,
        redacted=scenario == "redacted_tool_loop",
        checked=not stream,
        text_with_tools=provider.text_with_tools,
    )
    marks: list[Any] = [
        pytest.mark.api,
        pytest.mark.skipif(
            not _env_available(provider.env),
            reason=f"Requires {', '.join(provider.env)}",
        ),
    ]
    if gap:
        # not strict: a real model may not produce the affected content
        marks.append(
            pytest.mark.xfail(strict=False, reason=gap.reason, raises=gap.raises)
        )
    return pytest.param(
        provider,
        responses_api,
        stream,
        scenario,
        id=f"{provider.name}-{'responses' if responses_api else 'chat'}"
        f"-{'stream' if stream else 'nostream'}-{scenario}",
        marks=marks,
    )


LIVE_MATRIX = [
    _live_param(provider, responses_api, stream, scenario)
    for provider in LIVE_PROVIDERS
    for responses_api in provider.responses_api
    for stream in provider.stream
    for scenario in provider.scenarios
]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("provider,responses_api,stream,scenario", LIVE_MATRIX)
async def test_live_reasoning_round_trip(
    live_proxy: LiteLLMProxy,
    provider: LiveProvider,
    responses_api: bool,
    stream: bool,
    scenario: str,
) -> None:
    model = proxy_model(
        live_proxy,
        f"live-{provider.name}",
        responses_api=responses_api,
        stream=stream,
        reasoning_effort="high",
    )
    # the second generate raises if the provider rejects the replayed turn
    turns = await LIVE_SCENARIOS[scenario](live_proxy, model)
    if turns.first.response is None:
        assert stream, "no upstream response captured for a non-streaming call"
        return
    if provider.check(turns.first.response, turns.second.request) == 0:
        # e.g. adaptive thinking that chose not to think on this turn
        pytest.skip("the provider returned no reasoning on the first turn")


def _live_marks(provider: LiveProvider) -> list[Any]:
    return [
        pytest.mark.api,
        pytest.mark.skipif(
            not _env_available(provider.env),
            reason=f"Requires {', '.join(provider.env)}",
        ),
    ]


LIVE_OPENAI = [p for p in LIVE_PROVIDERS if p.family == "openai"]

# upstreams whose own Responses API the provider uses by default
LIVE_RESPONSES_DEFAULT = [
    p for p in LIVE_PROVIDERS if p.family in ("openai", "grok", "meta")
]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [None, False], ids=["default-stream", "nostream"])
@pytest.mark.parametrize(
    "provider",
    [pytest.param(p, id=p.name, marks=_live_marks(p)) for p in LIVE_RESPONSES_DEFAULT],
)
async def test_live_responses_default_round_trip(
    live_proxy: LiteLLMProxy, provider: LiveProvider, stream: bool | None
) -> None:
    model_args = {} if stream is None else {"stream": stream}
    model = proxy_model(
        live_proxy,
        f"live-{provider.name}",
        reasoning_effort="high",
        memoize=False,
        **model_args,
    )
    assert isinstance(model.api, LiteLLMProxyAPI)
    assert model.api.responses_api is True
    # the second generate raises if the upstream rejects the replayed turn
    turns = await run_tool_loop(live_proxy, model)
    assert "input" in turns.second.request
    if turns.first.response is None:
        assert stream is None, "no upstream response captured for a non-streaming call"
        return
    if provider.check(turns.first.response, turns.second.request) == 0:
        pytest.skip("the model returned no reasoning on the first turn")


# generally available, unlike gpt-6-astra, so the key gate is enough; a lookup
# by name fails collection if the deployment is renamed or removed
LIVE_WEB_SEARCH = {p.name: p for p in LIVE_OPENAI}["gpt-5.5"]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(
            LIVE_WEB_SEARCH, id=LIVE_WEB_SEARCH.name, marks=_live_marks(LIVE_WEB_SEARCH)
        )
    ],
)
async def test_live_responses_default_web_search(
    live_proxy: LiteLLMProxy, provider: LiveProvider
) -> None:
    model = proxy_model(live_proxy, f"live-{provider.name}", memoize=False)
    output = await model.generate(
        "Use web search to find the current population of Reykjavik. "
        "Answer in one sentence.",
        tools=[web_search()],
    )
    assert output.stop_reason != "unknown", output.error
    tool_uses = [
        content
        for content in output.message.content
        if isinstance(content, ContentToolUse) and content.tool_type == "web_search"
    ]
    assert tool_uses, "OpenAI's built-in search was not used"


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(p, id=p.name, marks=_live_marks(p))
        for p in LIVE_PROVIDERS
        if p.family in ("anthropic", "gemini")
    ],
)
def test_live_chat_default_for_other_vendors(
    live_proxy: LiteLLMProxy, provider: LiveProvider
) -> None:
    model = proxy_model(live_proxy, f"live-{provider.name}", memoize=False)
    assert isinstance(model.api, LiteLLMProxyAPI)
    assert not model.api.responses_api


LIVE_EFFORTS: list[
    Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
] = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]

LIVE_GEMINI_EFFORT_MODELS = [p.name for p in LIVE_PROVIDERS if p.family == "gemini"] + [
    name for name, _ in LIVE_GEMINI_EFFORT_ONLY
]

LIVE_GEMINI_EFFORT_SENT: dict[tuple[str, str], dict[str, Any] | None] = {
    ("gemini-3.8-flash", "minimal"): {"thinkingLevel": "low"},
    ("gemini-3.8-flash", "max"): {"thinkingLevel": "high"},
    ("gemini-3.1-pro", "minimal"): {"thinkingLevel": "low"},
    ("gemini-3.1-pro", "none"): None,
    ("gemini-2.5-pro", "none"): None,
    ("gemini-2.5-pro", "max"): {"thinkingBudget": 32000},
    ("gemini-2.5-flash", "high"): {"thinkingBudget": 16000},
}
"""Expected `thinkingConfig` fields for some requests (None: no config)."""


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.api
@pytest.mark.skipif(
    not _env_available(("GOOGLE_API_KEY",)), reason="Requires GOOGLE_API_KEY"
)
@pytest.mark.parametrize("name", LIVE_GEMINI_EFFORT_MODELS)
async def test_live_gemini_reasoning_effort(
    live_proxy: LiteLLMProxy, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every reasoning effort succeeds against Gemini, mapped as natively."""
    lowered: list[str] = []

    def warning(message: str) -> None:
        if "does not accept reasoning_effort" in message:
            lowered.append(message)

    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warning)
    api = proxy_model(live_proxy, f"live-{name}", memoize=False).api
    assert isinstance(api, LiteLLMProxyAPI)
    for effort in LIVE_EFFORTS:
        call_id = str(uuid.uuid4())
        result = await api.generate(
            [ChatMessageUser(content="Reply with the single word: ok")],
            [],
            "none",
            GenerateConfig(
                reasoning_effort=effort,
                max_retries=0,
                extra_headers={CALL_ID_HEADER: call_id},
            ),
        )
        output = result[0] if isinstance(result, tuple) else result
        assert isinstance(output, ModelOutput), f"{effort}: {output}"
        assert live_proxy.capture_dir is not None
        request = upstream_exchange(live_proxy.capture_dir, call_id).request
        sent = (request.get("generationConfig") or {}).get("thinkingConfig")
        print(f"{name} {effort}: {sent}")
        if (name, effort) in LIVE_GEMINI_EFFORT_SENT:
            expected = LIVE_GEMINI_EFFORT_SENT[(name, effort)]
            if expected is None:
                assert sent is None, f"{effort}: {sent}"
            else:
                assert sent is not None, f"{effort}: no thinkingConfig"
                assert expected.items() <= sent.items(), f"{effort}: {sent}"
    # the mapping is up front, so the proxy rejected nothing
    assert lowered == []


LIVE_EFFORT_SENT: dict[str, dict[str, str | None]] = {
    "grok": {"none": None, "max": "xhigh"},
    "meta": {"none": None},
}
"""Efforts not sent as requested, and what is sent instead (None: no effort)."""


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("responses_api", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(p, id=p.name, marks=_live_marks(p))
        for p in LIVE_PROVIDERS
        if p.family in LIVE_EFFORT_SENT
    ],
)
async def test_live_reasoning_effort_lowered(
    live_proxy: LiteLLMProxy, provider: LiveProvider, responses_api: bool
) -> None:
    """Every reasoning effort succeeds against Grok and Muse, lowered as natively."""
    api = proxy_model(
        live_proxy, f"live-{provider.name}", responses_api=responses_api, memoize=False
    ).api
    assert isinstance(api, LiteLLMProxyAPI)
    expected_sent = LIVE_EFFORT_SENT[provider.family]
    for effort in LIVE_EFFORTS:
        call_id = str(uuid.uuid4())
        result = await api.generate(
            [ChatMessageUser(content="Reply with the single word: ok")],
            [],
            "none",
            GenerateConfig(
                reasoning_effort=effort,
                max_retries=0,
                extra_headers={CALL_ID_HEADER: call_id},
            ),
        )
        output = result[0] if isinstance(result, tuple) else result
        assert isinstance(output, ModelOutput), f"{effort}: {output}"
        assert live_proxy.capture_dir is not None
        request = upstream_exchange(live_proxy.capture_dir, call_id).request
        sent = (
            (request.get("reasoning") or {}).get("effort")
            if responses_api
            else request.get("reasoning_effort")
        )
        assert sent == expected_sent.get(effort, effort), f"{effort}: {sent}"


LIVE_META = [p for p in LIVE_PROVIDERS if p.family == "meta"]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("responses_api", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize(
    "provider",
    [pytest.param(p, id=p.name, marks=_live_marks(p)) for p in LIVE_META],
)
async def test_live_meta_request_shaping(
    live_proxy: LiteLLMProxy, provider: LiveProvider, responses_api: bool
) -> None:
    """Requests with parameters Meta rejects succeed, shaped as natively."""
    model = proxy_model(
        live_proxy, f"live-{provider.name}", responses_api=responses_api, memoize=False
    )

    async def generate(
        tool_choice: ToolChoice, **config: Any
    ) -> tuple[ModelOutput, dict[str, Any]]:
        call_id = str(uuid.uuid4())
        output = await model.generate(
            "What is the weather in Paris?",
            tools=[get_weather()],
            tool_choice=tool_choice,
            config=GenerateConfig(extra_headers={CALL_ID_HEADER: call_id}, **config),
        )
        assert live_proxy.capture_dir is not None
        return output, upstream_exchange(live_proxy.capture_dir, call_id).request

    output, request = await generate(ToolFunction(name="get_weather"))
    assert request.get("tool_choice", "auto") == "auto", request.get("tool_choice")
    assert (output.metadata or {})["tool_choice_degraded"]["used"] == {"type": "auto"}

    output, request = await generate("none")
    assert not request.get("tools") and "tool_choice" not in request
    assert not output.message.tool_calls

    output, request = await generate(
        "auto", logprobs=True, top_logprobs=2, stop_seqs=["xyz"], num_choices=2
    )
    assert output.stop_reason != "unknown", output.error
    assert not {"logprobs", "top_logprobs", "stop", "n"} & request.keys()
    assert not any("logprobs" in item for item in request.get("include") or [])
