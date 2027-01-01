"""Gemini tool calling through the LiteLLM proxy.

Thought signatures on replayed tool calls, no function-calling hint,
recovery from MALFORMED_FUNCTION_CALL, which LiteLLM reports as a plain `stop`,
and tool results that are JSON objects, which LiteLLM would otherwise send as
the function response itself (see
`inspect_ai.model._providers._litellm_proxy_gemini`). The proxy alias
deliberately does not contain "gemini": LiteLLM's pre-call hook then strips
the signature it embedded in each tool call id, as it does for production
aliases such as `google/<codename>`.
"""

import base64
import json
from collections.abc import Iterator
from typing import Any, NamedTuple

import httpx
import pytest
from openai import InternalServerError
from openai.types.chat import ChatCompletionMessageParam
from tenacity import RetryError
from test_helpers.litellm_proxy.proxy import (
    LiteLLMProxy,
    isolate_model_info,
    run_litellm_proxy,
    skip_if_no_litellm_proxy,
)
from test_helpers.litellm_proxy.stubs import (
    SSE,
    FakeUpstream,
    Reply,
    StubRequest,
    fake_upstream,
    gemini_response,
)
from test_helpers.utils import skip_if_no_openai_package

from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai.event import ModelEvent
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelOutput,
    ModelUsage,
    StopReason,
    execute_tools,
    get_model,
)
from inspect_ai.model._model_output import ChatCompletionChoice
from inspect_ai.model._providers._gemini_function_calling import (
    DEFAULT_MALFORMED_FUNCTION_MESSAGE,
    MALFORMED_FUNCTION_RETRY_PROMPT,
)
from inspect_ai.model._providers._litellm_proxy_gemini import (
    malformed_function_call,
    with_json_tool_results_wrapped,
)
from inspect_ai.tool import Tool, ToolCall, tool

PLACEHOLDER_SIGNATURE = base64.b64encode(b"skip_thought_signature_validator").decode()
TEXT_FUNCTION_CALL = "call:default_api:get_weather{city:Paris}"
# run 1061: an OpenAPI document read with curl; Vertex rejects `$ref` keys in a
# function response (400 "The referenced name ... does not match to a display_name
# in the function_response.parts")
OPENAPI_DOCUMENT = json.dumps(
    {
        "openapi": "3.1.0",
        "paths": {
            "/campaign": {
                "post": {"requestBody": {"$ref": "#/components/schemas/ConfigBody"}}
            }
        },
        "components": {"schemas": {"ConfigBody": {"type": "object"}}},
    },
    indent=4,
)


@pytest.fixture(autouse=True)
def isolated_model_info(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_model_info(monkeypatch)


@tool
def get_weather() -> Tool:
    async def execute(city: str) -> str:
        """Get the current weather for a city.

        Args:
            city: Name of the city.
        """
        return f"It is sunny in {city}."

    return execute


@tool
def get_city_api() -> Tool:
    async def execute(city: str) -> str:
        """Get the OpenAPI document of a city's campaign API.

        Args:
            city: Name of the city.
        """
        return OPENAPI_DOCUMENT

    return execute


# Unit tests for the tool result wrapping -------------------------------------


def test_json_object_tool_results_are_wrapped_for_litellm() -> None:
    messages: list[ChatCompletionMessageParam] = [
        {"role": "user", "content": "{not a tool result}"},
        {"role": "tool", "tool_call_id": "c1", "content": OPENAPI_DOCUMENT},
        {"role": "tool", "tool_call_id": "c2", "content": '  \n{"a": 1}'},
        {"role": "tool", "tool_call_id": "c3", "content": "[1, 2]"},
        {"role": "tool", "tool_call_id": "c4", "content": "{not json"},
        {"role": "tool", "tool_call_id": "c5", "content": "total 0"},
    ]
    wrapped = with_json_tool_results_wrapped(messages)
    assert wrapped[0] == messages[0]
    for index, original in ((1, OPENAPI_DOCUMENT), (2, '  \n{"a": 1}')):
        message, wrapped_message = messages[index], wrapped[index]
        assert message["role"] == "tool" and wrapped_message["role"] == "tool"
        content = wrapped_message["content"]
        assert isinstance(content, str)
        assert json.loads(content) == {"content": original}
        assert wrapped_message["tool_call_id"] == message["tool_call_id"]
    # a list, broken JSON and plain text LiteLLM already sends under `content`
    assert wrapped[3:] == messages[3:]


# Unit tests for the turn classifier ------------------------------------------


def _output(
    content: str | list[Any],
    tool_calls: list[ToolCall] | None = None,
    stop_reason: StopReason = "stop",
) -> ModelOutput:
    return ModelOutput(
        model="google/boston",
        choices=[
            ChatCompletionChoice(
                message=ChatMessageAssistant(content=content, tool_calls=tool_calls),
                stop_reason=stop_reason,
            )
        ],
    )


def test_malformed_function_call_recognizes_litellm_turns() -> None:
    # run 1040's empty turns: reasoning (summary and signature), no text, no call
    reasoning = [
        ContentReasoning(reasoning="sig", redacted=True, internal="thought_signatures"),
        ContentReasoning(reasoning="**Analyzing**", internal="reasoning_content"),
        ContentText(text=""),
    ]
    assert malformed_function_call(_output(reasoning), None) == (
        DEFAULT_MALFORMED_FUNCTION_MESSAGE
    )
    assert malformed_function_call(_output("\n"), None) == (
        DEFAULT_MALFORMED_FUNCTION_MESSAGE
    )
    # a function call written as text is quoted back
    text = "call:default_api:bash{command:nl -ba lib/compiler.js | sed -n '1,10p'}"
    assert (
        malformed_function_call(_output([*reasoning[:1], ContentText(text=text)]), None)
        == text
    )
    assert (
        malformed_function_call(_output("print(default_api.bash(command='ls'))"), None)
        is not None
    )
    # no choice at all (LiteLLM 1.96 for a content-less candidate)
    assert malformed_function_call(ModelOutput(model="m"), None) == (
        DEFAULT_MALFORMED_FUNCTION_MESSAGE
    )
    # LiteLLM's native finish reason wins even with text
    response = {
        "choices": [
            {
                "provider_specific_fields": {
                    "native_finish_reason": "MALFORMED_FUNCTION_CALL"
                }
            }
        ]
    }
    assert malformed_function_call(_output("Sure."), response) == "Sure."


def test_malformed_function_call_leaves_sound_turns_alone() -> None:
    call = ToolCall(
        id="call_1__thought__sig", function="get_weather", arguments={"city": "Paris"}
    )
    assert malformed_function_call(_output("", [call]), None) is None
    assert malformed_function_call(_output("It is sunny in Paris."), None) is None
    assert malformed_function_call(_output("", stop_reason="max_tokens"), None) is None
    assert (
        malformed_function_call(_output("Let me call the default_api tool."), None)
        is None
    )


# LiteLLM's 500 for a non-streamed malformed turn, against a fake proxy -------


def litellm_500(message: str, routing: str = "No fallback was attempted.") -> Reply:
    return Reply(
        500,
        {
            "error": {
                "message": f"litellm.InternalServerError: GeminiException "
                f"InternalServerError - {message}\n\nLiteLLM: model group "
                f"'gemini/fake' failed with the error above. {routing}",
                "type": "internal_server_error",
                "param": None,
                "code": "500",
            }
        },
    )


MALFORMED_500 = litellm_500(
    "Gemini finished with MALFORMED_FUNCTION_CALL and returned no output"
)
"""What LiteLLM 1.112 and later answer once their own resends are used up."""

FALLBACK_FAILED = (
    "Fallback to backup also failed: litellm.InternalServerError: "
    "GeminiException InternalServerError - "
)


def chat_completion(
    text: str | None, tool_call: bool, prompt_tokens: int, completion_tokens: int
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_call:
        message["tool_calls"] = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
            }
        ]
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "gemini/fake",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if tool_call else "stop",
                "message": message,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


async def generate_against_fake_proxy(
    replies: list[dict[str, Any] | Reply], model: str = "gemini/fake"
) -> tuple[ModelOutput, list[dict[str, Any]]]:
    """Generate one non-streamed tool turn against a proxy that answers `replies` in order."""
    with fake_upstream(lambda request: replies.pop(0)) as proxy:
        output = await get_model(
            f"litellm-proxy/{model}",
            base_url=f"http://127.0.0.1:{proxy.port}/v1",
            api_key="sk-fake",
            config=GenerateConfig(max_retries=0),
            model_info=False,
            stream=False,
            # the OpenAI client would resend each 500 twice itself
            max_retries=0,
        ).generate(
            [ChatMessageUser(content="Weather in Paris?")], tools=[get_weather()]
        )
        return output, [request.body for request in proxy.requests]


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "malformed",
    [
        MALFORMED_500,
        # the turn is the primary model's, whatever its fallback then did
        litellm_500(
            "Gemini finished with MALFORMED_FUNCTION_CALL and returned no output",
            FALLBACK_FAILED + "The model is overloaded.",
        ),
    ],
)
async def test_malformed_function_call_reported_as_500_is_retried(
    malformed: Reply,
) -> None:
    output, requests = await generate_against_fake_proxy(
        [malformed, chat_completion(None, True, 120, 20)]
    )
    assert output.message.tool_calls
    retry = requests[1]["messages"]
    assert retry[-2]["content"].startswith("I attempted to call a function but")
    assert retry[-1]["content"] == MALFORMED_FUNCTION_RETRY_PROMPT
    assert requests[0]["tool_choice"] == "auto"
    assert requests[1]["tool_choice"] == "required"
    assert output.metadata == {"malformed_function_call_attempts": 1}
    # the 500 reports no usage, so only the request that answered is counted
    assert output.usage is not None and output.usage.output_tokens == 20
    assert output.input_context_tokens == 120


@skip_if_no_openai_package
async def test_malformed_function_call_reported_as_500_exhausts_attempts() -> None:
    init_transcript(Transcript())
    output, requests = await generate_against_fake_proxy([MALFORMED_500] * 3)
    assert len(requests) == 3
    assert "I seem to have had trouble calling a function" in output.message.text
    assert output.metadata == {"malformed_function_call_attempts": 3}
    assert output.usage is None
    # the log keeps the proxy's answer to the last attempt
    [event] = [e for e in transcript().events if isinstance(e, ModelEvent)]
    assert event.call is not None and event.call.error
    assert event.call.response is not None and event.call.response["code"] == "500"


@skip_if_no_openai_package
async def test_rejection_after_malformed_function_call_reported_as_500() -> None:
    # the corrective exchange no longer fits the context window
    too_long = Reply(
        400,
        {
            "error": {
                "message": "litellm.ContextWindowExceededError: "
                "litellm.BadRequestError: ContextWindowExceededError: "
                "GeminiException - The input token count exceeds the maximum "
                "number of tokens allowed.",
                "type": None,
                "code": "400",
            }
        },
    )
    output, _ = await generate_against_fake_proxy([MALFORMED_500, too_long])
    assert output.stop_reason == "model_length"
    # the model generated the malformed turn, whose usage the proxy withheld
    assert output._rejection is False
    assert output.usage is None


@skip_if_no_openai_package
async def test_context_size_is_the_first_reported_prompt() -> None:
    # a 500, then a malformed turn LiteLLM returns (it has text), then a call
    output, _ = await generate_against_fake_proxy(
        [
            MALFORMED_500,
            chat_completion(TEXT_FUNCTION_CALL, False, 110, 5),
            chat_completion(None, True, 130, 20),
        ]
    )
    assert output.metadata == {"malformed_function_call_attempts": 2}
    assert output.usage is not None and output.usage.input_tokens == 240
    assert output.input_context_tokens == 110


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "reply,model",
    [
        # other failures of a Gemini upstream
        (
            litellm_500(
                "Gemini finished with MALFORMED_RESPONSE and returned no output"
            ),
            "gemini/fake",
        ),
        (litellm_500("The model is overloaded."), "gemini/fake"),
        # an overloaded model whose fallback then made a malformed call
        (
            litellm_500(
                "The model is overloaded.",
                FALLBACK_FAILED + "Gemini finished with MALFORMED_FUNCTION_CALL "
                "and returned no output",
            ),
            "gemini/fake",
        ),
        # the same words from an upstream that isn't Gemini
        (MALFORMED_500, "openai/fake"),
    ],
)
async def test_other_500s_are_still_raised(reply: Reply, model: str) -> None:
    replies: list[dict[str, Any] | Reply] = [reply, reply]
    with pytest.raises(RetryError) as ex:
        await generate_against_fake_proxy(replies, model)
    assert isinstance(ex.value.last_attempt.exception(), InternalServerError)
    # one request: the second reply was not asked for
    assert replies == [reply]


# Docker tests against a fake Gemini upstream --------------------------------


class Script:
    """Gemini responses to serve next, in order; the fake's default after that."""

    def __init__(self) -> None:
        self.queue: list[dict[str, Any]] = []

    def route(self, request: StubRequest) -> dict[str, Any] | SSE | None:
        path = request.path.split("?")[0]
        if ":generateContent" not in path and ":streamGenerateContent" not in path:
            return None
        response = self.queue.pop(0) if self.queue else gemini_response(request.body)
        return SSE([(None, response)]) if "streamGenerateContent" in path else response


def malformed_response(with_thought: bool = True) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "finishReason": "MALFORMED_FUNCTION_CALL",
        "finishMessage": "Malformed function call: print(default_api.get_weather(city='Paris'))",
        "index": 0,
    }
    if with_thought:
        candidate["content"] = {
            "role": "model",
            "parts": [
                {
                    "text": "**Checking the weather**",
                    "thought": True,
                    "thoughtSignature": base64.b64encode(
                        b"malformed-turn-signature"
                    ).decode(),
                }
            ],
        }
    return {
        "candidates": [candidate],
        "usageMetadata": {
            "promptTokenCount": 100,
            "thoughtsTokenCount": 7,
            "totalTokenCount": 107,
        },
        "modelVersion": "stub-gemini",
    }


def tool_call_response() -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "**Checking the weather**", "thought": True},
                        {
                            "functionCall": {
                                "name": "get_weather",
                                "args": {"city": "Paris"},
                            },
                            "thoughtSignature": base64.b64encode(
                                b"recovered-call-signature"
                            ).decode(),
                        },
                    ],
                },
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 10,
            "thoughtsTokenCount": 10,
            "totalTokenCount": 120,
        },
        "modelVersion": "stub-gemini",
    }


def text_function_call_response() -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"text": "**Checking the weather**", "thought": True},
                        {
                            "text": TEXT_FUNCTION_CALL,
                            "thoughtSignature": base64.b64encode(
                                b"text-call-signature"
                            ).decode(),
                        },
                    ],
                },
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 11,
            "thoughtsTokenCount": 5,
            "totalTokenCount": 116,
        },
        "modelVersion": "stub-gemini",
    }


class GeminiProxy(NamedTuple):
    proxy: LiteLLMProxy
    upstream: FakeUpstream
    script: Script
    reports_malformed: bool
    """Whether this LiteLLM answers a non-streamed malformed turn with a 500 (1.112 and later), which carries no usage."""


@pytest.fixture(scope="module")
def gemini_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[GeminiProxy]:
    script = Script()
    with fake_upstream(script.route) as upstream:
        config = {
            "model_list": [
                {
                    "model_name": "google/fake",
                    "litellm_params": {
                        "model": "gemini/gemini-3-pro-preview",
                        "api_base": f"{upstream.docker_url}/v1beta",
                        "api_key": "fake",
                        # LiteLLM 1.112 and later would resend a non-streamed
                        # malformed turn twice before answering
                        "num_retries": 0,
                    },
                }
            ]
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-gemini"), config
        ) as proxy:
            script.queue = [malformed_response()]
            probe = httpx.post(
                f"{proxy.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {proxy.api_key}"},
                json={
                    "model": "google/fake",
                    "messages": [{"role": "user", "content": "Weather in Paris?"}],
                },
                timeout=60,
            )
            script.queue = []
            yield GeminiProxy(
                proxy=proxy,
                upstream=upstream,
                script=script,
                reports_malformed=probe.status_code == 500,
            )


def gemini_model(proxy: LiteLLMProxy, stream: bool) -> Model:
    return get_model(
        "litellm-proxy/google/fake",
        base_url=proxy.base_url,
        api_key=proxy.api_key,
        config=GenerateConfig(max_retries=0),
        stream=stream,
        # the OpenAI client would resend a 500 twice itself
        max_retries=0,
    )


async def generate(
    gemini: GeminiProxy, model: Model, messages: list[ChatMessage], tools: list[Tool]
) -> tuple[ModelOutput, list[dict[str, Any]]]:
    """Generate and return the upstream requests the turn produced."""
    before = len(gemini.upstream.requests)
    output = await model.generate(messages, tools=tools)
    return output, [r.body for r in gemini.upstream.requests[before:]]


def model_parts(request: dict[str, Any]) -> list[list[dict[str, Any]]]:
    return [c["parts"] for c in request["contents"] if c.get("role") == "model"]


def all_text(value: Any) -> str:
    """Every `text` field in a request, wherever LiteLLM placed it."""
    if isinstance(value, dict):
        return "".join(str(v) if k == "text" else all_text(v) for k, v in value.items())
    if isinstance(value, list):
        return "".join(all_text(v) for v in value)
    return ""


def texts(request: dict[str, Any], role: str) -> list[str]:
    return [
        part["text"]
        for content in request["contents"]
        if content.get("role") == role
        for part in content["parts"]
        if "text" in part and not part.get("thought")
    ]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True], ids=["nostream", "stream"])
async def test_tool_call_signature_survives_replay(
    gemini_proxy: GeminiProxy, stream: bool
) -> None:
    model = gemini_model(gemini_proxy.proxy, stream)
    tools = [get_weather()]
    messages: list[ChatMessage] = [ChatMessageUser(content="Weather in Paris?")]
    first, _ = await generate(gemini_proxy, model, messages, tools)
    messages.append(first.message)
    tool_messages, _ = await execute_tools(messages, tools)
    messages.extend(tool_messages)
    _, requests = await generate(gemini_proxy, model, messages, tools)
    (parts,) = model_parts(requests[0])
    calls = [part for part in parts if "function_call" in part]
    assert len(calls) == 2
    # the fake signs the first of its two parallel calls; without the
    # signature in its own field LiteLLM would send the placeholder instead
    assert calls[0]["thoughtSignature"] == (
        base64.b64encode(b"stub-gemini-signature-1").decode()
    )
    assert calls[0]["thoughtSignature"] != PLACEHOLDER_SIGNATURE


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_json_object_tool_result_is_sent_under_content(
    gemini_proxy: GeminiProxy,
) -> None:
    model = gemini_model(gemini_proxy.proxy, stream=False)
    tools = [get_city_api()]
    messages: list[ChatMessage] = [ChatMessageUser(content="Read the Paris API.")]
    first, _ = await generate(gemini_proxy, model, messages, tools)
    messages.append(first.message)
    tool_messages, _ = await execute_tools(messages, tools)
    messages.extend(tool_messages)
    _, requests = await generate(gemini_proxy, model, messages, tools)
    responses = [
        (part.get("function_response") or part["functionResponse"])["response"]
        for content in requests[0]["contents"]
        for part in content["parts"]
        if "function_response" in part or "functionResponse" in part
    ]
    # the fake makes two parallel calls; LiteLLM would have sent each document
    # itself as the response, `$ref` keys and all
    assert len(responses) == 2
    assert all(response == {"content": OPENAPI_DOCUMENT} for response in responses)


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_no_function_calling_hint_with_tools(gemini_proxy: GeminiProxy) -> None:
    model = gemini_model(gemini_proxy.proxy, stream=False)
    system = ChatMessageSystem(content="Be brief.")
    user = ChatMessageUser(content="Weather in Paris?")
    _, (with_tools,) = await generate(
        gemini_proxy, model, [system, user], [get_weather()]
    )
    # where the system text lands (system_instruction, or the first user turn
    # on LiteLLM 1.96 for a model its map doesn't know) is LiteLLM's business
    assert "Be brief." in all_text(with_tools)
    assert "default_api" not in all_text(with_tools)
    _, (no_system,) = await generate(gemini_proxy, model, [user], [get_weather()])
    assert all_text(no_system) == "Weather in Paris?"


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True], ids=["nostream", "stream"])
@pytest.mark.parametrize("with_thought", [True, False], ids=["thought", "bare"])
async def test_malformed_function_call_is_retried(
    gemini_proxy: GeminiProxy, stream: bool, with_thought: bool
) -> None:
    gemini_proxy.script.queue = [malformed_response(with_thought), tool_call_response()]
    model = gemini_model(gemini_proxy.proxy, stream)
    output, requests = await generate(
        gemini_proxy,
        model,
        [ChatMessageUser(content="Weather in Paris?")],
        [get_weather()],
    )
    assert len(requests) == 2
    assert (
        output.message.tool_calls
        and output.message.tool_calls[0].function == "get_weather"
    )
    retry = requests[1]
    assert texts(retry, "model")[-1].startswith(
        "I attempted to call a function but produced: "
    )
    assert texts(retry, "user")[-1] == MALFORMED_FUNCTION_RETRY_PROMPT
    assert retry["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
    assert requests[0]["toolConfig"]["functionCallingConfig"]["mode"] == "AUTO"
    assert output.metadata == {"malformed_function_call_attempts": 1}
    # usage counts the discarded attempt (7 reasoning tokens) as well, unless
    # the proxy reported it as an error
    reported = gemini_proxy.reports_malformed and not stream
    assert output.usage is not None
    assert output.usage.output_tokens == (0 if reported else 7) + 20
    # the context size is one request's prompt, not the sum
    assert output.input_context_tokens == 100


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_text_function_call_is_retried(gemini_proxy: GeminiProxy) -> None:
    gemini_proxy.script.queue = [text_function_call_response(), tool_call_response()]
    model = gemini_model(gemini_proxy.proxy, stream=True)
    output, requests = await generate(
        gemini_proxy,
        model,
        [ChatMessageUser(content="Weather in Paris?")],
        [get_weather()],
    )
    assert len(requests) == 2
    assert output.message.tool_calls
    assert texts(requests[1], "model")[-1] == (
        f"I attempted to call a function but produced: {TEXT_FUNCTION_CALL}"
    )


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_malformed_function_call_exhausts_attempts(
    gemini_proxy: GeminiProxy,
) -> None:
    gemini_proxy.script.queue = [malformed_response() for _ in range(3)]
    model = gemini_model(gemini_proxy.proxy, stream=False)
    output, requests = await generate(
        gemini_proxy,
        model,
        [ChatMessageUser(content="Weather in Paris?")],
        [get_weather()],
    )
    assert len(requests) == 3
    assert not output.message.tool_calls
    assert "I seem to have had trouble calling a function" in output.message.text
    assert output.metadata == {"malformed_function_call_attempts": 3}
    if gemini_proxy.reports_malformed:
        assert output.usage is None
    else:
        assert output.usage == ModelUsage(
            input_tokens=300, output_tokens=21, total_tokens=321, reasoning_tokens=21
        )
        assert output.input_context_tokens == 100
    assert gemini_proxy.script.queue == []


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_sound_turns_are_not_retried(gemini_proxy: GeminiProxy) -> None:
    model = gemini_model(gemini_proxy.proxy, stream=True)
    output, requests = await generate(
        gemini_proxy, model, [ChatMessageUser(content="Hello")], []
    )
    assert len(requests) == 1
    assert output.metadata is None
    assert output.message.text == "Hello! Ask me about the weather."
