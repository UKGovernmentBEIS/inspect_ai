from typing import Literal
from uuid import uuid4

import anyio
import pytest
from test_helpers.utils import skip_if_no_moonshot

from inspect_ai._util.content import ContentReasoning
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    get_model,
)


@pytest.fixture
def mock_moonshot_env(monkeypatch):
    """Mock required Moonshot environment variables."""
    monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")


@pytest.fixture
def _warn_once_messages():
    # warn_once dedupes via a module-level list; clear it and yield it so the
    # test can assert on what was emitted. caplog isn't reliable here because
    # init_logger sets propagate=False on the inspect_ai logger once any
    # earlier test triggers it.
    from inspect_ai._util import logger as _inspect_logger

    _inspect_logger._warned.clear()
    yield _inspect_logger._warned
    _inspect_logger._warned.clear()


def test_moonshot_kimi_k3_drops_fixed_sampling_params(
    mock_moonshot_env, _warn_once_messages
):
    """Kimi K3 uses fixed sampling — sampling params must be omitted, with a warning."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3")
    params = api.completion_params(
        config=GenerateConfig(
            temperature=0.7,
            top_p=0.9,
            frequency_penalty=0.5,
            presence_penalty=0.5,
            max_tokens=100,
        ),
        tools=False,
    )
    assert "temperature" not in params
    assert "top_p" not in params
    assert "frequency_penalty" not in params
    assert "presence_penalty" not in params
    assert params["max_tokens"] == 100
    for param in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
        assert any(param in m and "kimi-k3" in m for m in _warn_once_messages), (
            f"expected a warning for dropped {param}"
        )


def test_moonshot_kimi_k3_no_warning_when_params_unset(
    mock_moonshot_env, _warn_once_messages
):
    """No warning should be emitted when the user never set the fixed params."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3")
    api.completion_params(config=GenerateConfig(max_tokens=100), tools=False)
    assert not any("fixed sampling" in m for m in _warn_once_messages)


@pytest.mark.parametrize("model", ["kimi-k3", "kimi-k3.1-pro", "kimi-k3.2-flash"])
@pytest.mark.parametrize(
    "effort,expected",
    [
        ("none", "low"),
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
    ],
)
def test_moonshot_kimi_k3_maps_reasoning_effort(
    mock_moonshot_env, _warn_once_messages, model, effort, expected
):
    """K3 models get low through max unchanged; `none` and `minimal` map silently.

    `none` maps to `low` because omitting the field would select the default, `max`.
    """
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name=model)
    params = api.completion_params(
        config=GenerateConfig(reasoning_effort=effort), tools=False
    )
    assert params["reasoning_effort"] == expected
    assert not any("reasoning_effort" in m for m in _warn_once_messages)


def test_moonshot_kimi_k2_6_preserves_reasoning_effort(
    mock_moonshot_env, _warn_once_messages
):
    """The K3 effort mapping doesn't apply to other Kimi models."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k2.6")
    params = api.completion_params(
        config=GenerateConfig(reasoning_effort="medium"), tools=False
    )
    assert params["reasoning_effort"] == "medium"
    assert not _warn_once_messages


def test_moonshot_kimi_k3_coerces_forced_tool_choice(
    mock_moonshot_env, _warn_once_messages
):
    """K3 rejects named tool_choice (incompatible with thinking) — coerce to "any"."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.tool import ToolFunction

    api = MoonshotAPI(model_name="kimi-k3")
    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice=ToolFunction(name="addition"), config=GenerateConfig()
    )
    assert tool_choice == "any"
    assert any("addition" in m and "kimi-k3" in m for m in _warn_once_messages), (
        "expected a warning for coerced tool_choice"
    )

    # non-forced choices pass through without warning
    _warn_once_messages.clear()
    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice="auto", config=GenerateConfig()
    )
    assert tool_choice == "auto"
    assert not _warn_once_messages


def test_moonshot_kimi_k2_6_drops_forced_tool_choice(
    mock_moonshot_env, _warn_once_messages
):
    """Non-K3 Kimi models reject both named and 'required' tool_choice with thinking — coerce to "auto"."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.tool import ToolFunction

    api = MoonshotAPI(model_name="kimi-k2.6")
    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice=ToolFunction(name="addition"), config=GenerateConfig()
    )
    assert tool_choice == "auto"
    assert any(
        "addition" in m and "kimi-k2.6" in m and '"auto"' in m
        for m in _warn_once_messages
    ), "expected a warning for dropped tool forcing"


def test_moonshot_kimi_k2_6_coerces_any_tool_choice(
    mock_moonshot_env, _warn_once_messages
):
    """Explicit tool_choice="any" (sent as 'required') also 400s on non-K3 Kimi — coerce to "auto"."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k2.6")
    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice="any", config=GenerateConfig()
    )
    assert tool_choice == "auto"
    assert any("kimi-k2.6" in m and '"auto"' in m for m in _warn_once_messages), (
        "expected a warning for coerced tool_choice"
    )

    # K3 accepts 'required', so "any" passes through there
    _warn_once_messages.clear()
    api = MoonshotAPI(model_name="kimi-k3")
    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice="any", config=GenerateConfig()
    )
    assert tool_choice == "any"
    assert not _warn_once_messages


@pytest.mark.parametrize(
    "model", ["kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3.2-flash"]
)
def test_moonshot_later_k3_models_use_k3_handling(
    mock_moonshot_env, _warn_once_messages, model
):
    """Later K3 models share K3's constraints: fixed sampling, 'required' allowed, named tool_choice not."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.tool import ToolFunction

    api = MoonshotAPI(model_name=model)
    params = api.completion_params(
        config=GenerateConfig(temperature=0.7, top_p=0.9), tools=False
    )
    assert "temperature" not in params
    assert "top_p" not in params

    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice=ToolFunction(name="addition"), config=GenerateConfig()
    )
    assert tool_choice == "any"
    assert any("addition" in m and model in m for m in _warn_once_messages), (
        "expected a warning for coerced tool_choice"
    )

    _, tool_choice, _ = api.resolve_tools(
        tools=[], tool_choice="any", config=GenerateConfig()
    )
    assert tool_choice == "any"


def test_moonshot_thinking_disabled_preserves_forced_tool_choice(mock_moonshot_env):
    """Disabling thinking via extra_body lifts the named tool_choice restriction."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.tool import ToolFunction

    api = MoonshotAPI(model_name="kimi-k2.6")
    _, tool_choice, _ = api.resolve_tools(
        tools=[],
        tool_choice=ToolFunction(name="addition"),
        config=GenerateConfig(extra_body={"thinking": {"type": "disabled"}}),
    )
    assert tool_choice == ToolFunction(name="addition")


def test_moonshot_forwards_model_args(mock_moonshot_env):
    """Custom model args must reach the AsyncOpenAI client constructor."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3", default_headers={"X-Test": "yes"})
    assert api.client.default_headers.get("X-Test") == "yes"


def test_moonshot_kimi_k2_6_drops_fixed_sampling_params(mock_moonshot_env):
    """All Kimi thinking models use fixed sampling, not just K3."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k2.6")
    params = api.completion_params(
        config=GenerateConfig(temperature=0.7, top_p=0.9),
        tools=False,
    )
    assert "temperature" not in params
    assert "top_p" not in params


def test_moonshot_thinking_disabled_still_drops_sampling_params(mock_moonshot_env):
    """Fixed sampling applies even with thinking disabled (only the pinned value changes)."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k2.6")
    params = api.completion_params(
        config=GenerateConfig(
            temperature=0.7, extra_body={"thinking": {"type": "disabled"}}
        ),
        tools=False,
    )
    assert "temperature" not in params


def test_moonshot_legacy_model_preserves_sampling_params(mock_moonshot_env):
    """Legacy moonshot-v1 models accept sampling params as usual."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="moonshot-v1-8k")
    params = api.completion_params(
        config=GenerateConfig(temperature=0.7, top_p=0.9),
        tools=False,
    )
    assert params["temperature"] == 0.7
    assert params["top_p"] == 0.9


def test_moonshot_context_overflow_maps_to_model_length(mock_moonshot_env):
    """Moonshot's token-limit 400 (no error code) must map to stop_reason model_length."""
    import httpx2
    from openai import APIStatusError

    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3")
    response = httpx2.Response(
        status_code=400,
        request=httpx2.Request("POST", "https://api.moonshot.ai/v1/chat/completions"),
    )
    message = (
        "Invalid request: Your request exceeded model token limit: "
        "262144 (requested: 425573)"
    )
    ex = APIStatusError(
        message,
        response=response,
        body={"error": {"message": message, "type": "invalid_request_error"}},
    )
    output = api.handle_bad_request(ex)
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"

    # other 400s still pass through as errors
    other = APIStatusError(
        "some other error",
        response=response,
        body={"error": {"message": "some other error"}},
    )
    assert isinstance(api.handle_bad_request(other), Exception)


def test_moonshot_base_url_default(mock_moonshot_env):
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3")
    assert api.base_url == "https://api.moonshot.ai/v1"


def test_moonshot_retries_503_as_rate_limit(mock_moonshot_env) -> None:
    """503 must be retried as a rate limit (scales down adaptive concurrency)."""
    import httpx2
    from openai import InternalServerError

    from inspect_ai.model._model import RetryDecision
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3")

    def sdk_error(status_code: int, headers: dict[str, str] | None = None):
        response = httpx2.Response(
            status_code=status_code,
            headers=headers,
            request=httpx2.Request(
                "POST", "https://api.moonshot.ai/v1/chat/completions"
            ),
        )
        return InternalServerError("Server Error", response=response, body=None)

    # SDK-shaped 503 (honoring Retry-After when the server provides one)
    decision = api.should_retry(sdk_error(503, headers={"retry-after": "7"}))
    assert isinstance(decision, RetryDecision)
    assert decision.retry
    assert decision.kind == "rate_limit"
    assert decision.retry_after == 7

    # non-SDK exception shape carrying a 503 status code
    class ServiceUnavailableError(Exception):
        status_code = 503

    decision = api.should_retry(ServiceUnavailableError())
    assert isinstance(decision, RetryDecision)
    assert decision.retry
    assert decision.kind == "rate_limit"

    # other 5xx still classify as transient via the base
    decision = api.should_retry(sdk_error(500))
    assert isinstance(decision, RetryDecision)
    assert decision.retry
    assert decision.kind == "transient"

    # non-retryable statuses still don't retry
    class NotFoundError(Exception):
        status_code = 404

    assert not api.should_retry(NotFoundError())


async def test_moonshot_fills_empty_assistant_content(mock_moonshot_env):
    """The API rejects assistant messages with empty content — fill with NO_CONTENT."""
    from inspect_ai._util.constants import NO_CONTENT
    from inspect_ai.model._providers.moonshot import MoonshotAPI

    api = MoonshotAPI(model_name="kimi-k3")
    messages = await api.messages_to_openai(
        [
            ChatMessageUser(content="Say hello."),
            ChatMessageAssistant(content=""),
            ChatMessageAssistant(content="Hello!"),
        ]
    )
    assert messages[1]["content"] == NO_CONTENT
    assert messages[2]["content"] == "Hello!"


def _tool_call_completion(arguments: str):
    from openai.types.chat import ChatCompletion

    return ChatCompletion.model_validate(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": "kimi-k3",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "camera_0",
                                "type": "function",
                                "function": {"name": "camera", "arguments": arguments},
                            }
                        ],
                    },
                }
            ],
        }
    )


def test_moonshot_reads_doubled_empty_tool_arguments(mock_moonshot_env) -> None:
    """Moonshot returns `{}{}` for a call to a tool with no parameters."""
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.tool import ToolInfo

    api = MoonshotAPI(model_name="kimi-k3")
    tools = [ToolInfo(name="camera", description="Take a picture.")]
    completion = _tool_call_completion("{}{}")

    choices = api.chat_choices_from_completion(completion, tools)

    tool_calls = choices[0].message.tool_calls
    assert tool_calls is not None
    assert tool_calls[0].function == "camera"
    assert tool_calls[0].arguments == {}
    assert tool_calls[0].parse_error is None
    # the completion recorded in the log keeps what the API returned
    assert completion.choices[0].message.tool_calls[0].function.arguments == "{}{}"


@pytest.mark.parametrize("arguments", ['{"a": 1}{"a": 2}', '{}{"a": 1}', "{}{}{}"])
def test_moonshot_other_malformed_tool_arguments_still_fail(
    mock_moonshot_env, arguments: str
) -> None:
    from inspect_ai.model._providers.moonshot import MoonshotAPI
    from inspect_ai.tool import ToolInfo

    api = MoonshotAPI(model_name="kimi-k3")
    tools = [ToolInfo(name="camera", description="Take a picture.")]

    choices = api.chat_choices_from_completion(_tool_call_completion(arguments), tools)

    tool_calls = choices[0].message.tool_calls
    assert tool_calls is not None
    assert tool_calls[0].parse_error is not None


@skip_if_no_moonshot
async def test_moonshot_compatible() -> None:
    # K3 thinking is always on, so the token budget must cover reasoning
    # before any completion text is emitted.
    model = get_model(
        "moonshot/kimi-k3",
        config=GenerateConfig(max_tokens=2048),
    )
    message = ChatMessageUser(content="Hello Kimi!")
    res = await model.generate(input=[message])
    assert len(res.completion) >= 1


@skip_if_no_moonshot
async def test_moonshot_kimi_k3_fixed_sampling_live() -> None:
    """Unsupported params must be stripped/coerced before hitting the API (K3 rejects them)."""
    model = get_model(
        "moonshot/kimi-k3",
        config=GenerateConfig(
            temperature=0.7,
            top_p=0.9,
            frequency_penalty=0.5,
            presence_penalty=0.5,
            reasoning_effort="high",
            max_tokens=2048,
        ),
    )
    message = ChatMessageUser(content="Hello Kimi!")
    res = await model.generate(input=[message])
    assert res.choices


@skip_if_no_moonshot
async def test_moonshot_empty_assistant_message() -> None:
    """Replaying an empty assistant message must not 400 (filled with NO_CONTENT)."""
    model = get_model("moonshot/kimi-k3", config=GenerateConfig(max_tokens=2048))
    res = await model.generate(
        input=[
            ChatMessageUser(content="Say hello."),
            ChatMessageAssistant(content=""),
            ChatMessageUser(content="Please continue."),
        ]
    )
    assert len(res.completion) >= 1


@skip_if_no_moonshot
async def test_moonshot_kimi_k3_reasoning_content() -> None:
    """K3 thinking is always on; reasoning_content must surface as ContentReasoning."""
    model = get_model(
        "moonshot/kimi-k3",
        config=GenerateConfig(reasoning_effort="max", max_tokens=8192),
    )
    message = ChatMessageUser(content="Solve 3*x^3-5*x=1")
    res = await model.generate(input=[message])
    assert "<think>" not in res.completion
    content = res.choices[0].message.content
    assert isinstance(content, list)
    assert any(isinstance(c, ContentReasoning) for c in content)


@skip_if_no_moonshot
@pytest.mark.parametrize(
    "model", ["kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"]
)
@pytest.mark.parametrize("effort,alias", [("high", "medium"), ("max", "xhigh")])
async def test_moonshot_kimi_k3_effort_aliases(
    model: str, effort: Literal["high", "max"], alias: Literal["medium", "xhigh"]
) -> None:
    """The API runs `medium` as `high` and `xhigh` as `max` on these models.

    It returns 200 for any effort string, so success alone proves nothing.
    Changing the effort invalidates the prompt cache, so a cache hit shows that
    both requests ran at the same level.
    """
    lines = "\n".join(f"Item {i}: value {i * 37 % 101}" for i in range(260))
    prompt = f"Session {uuid4()}.\n{lines}\nReply with the word OK."
    async with get_model(f"moonshot/{model}") as model_api:
        await model_api.generate(
            prompt, config=GenerateConfig(reasoning_effort=effort, max_tokens=600)
        )
        await anyio.sleep(4)  # let the server finish writing the cache
        res = await model_api.generate(
            prompt, config=GenerateConfig(reasoning_effort=alias, max_tokens=600)
        )
    assert res.usage is not None
    assert res.usage.input_tokens_cache_read


@skip_if_no_moonshot
@pytest.mark.parametrize("model", ["kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"])
async def test_moonshot_kimi_k3_1_pro_tool_loop(model: str) -> None:
    """A forced tool call (sent as 'required') and its reasoning replay must not 400."""
    from test_helpers.tools import addition

    from inspect_ai.model import ChatMessage, execute_tools
    from inspect_ai.tool import ToolFunction

    model_api = get_model(
        f"moonshot/{model}",
        config=GenerateConfig(temperature=0.7, reasoning_effort="max", max_tokens=8192),
    )
    messages: list[ChatMessage] = [
        ChatMessageUser(content="Use the addition tool to compute 1 + 1.")
    ]
    res = await model_api.generate(
        input=messages,
        tools=[addition()],
        tool_choice=ToolFunction(name="addition"),
    )
    assert res.message.tool_calls
    content = res.message.content
    assert isinstance(content, list)
    assert any(isinstance(c, ContentReasoning) for c in content)
    messages.append(res.message)
    result = await execute_tools(messages, [addition()])
    messages.extend(result.messages)
    res = await model_api.generate(input=messages, tools=[addition()])
    assert "2" in res.completion
