"""Tests for the CompactionNative strategy."""

from typing import Callable

import pytest
from test_helpers.utils import skip_if_no_anthropic, skip_if_no_openai

from inspect_ai._util.content import ContentData, ContentDocument, ContentText
from inspect_ai._util.registry import RegistryInfo, set_registry_info
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelUsage,
)
from inspect_ai.model._compaction.native import CompactionNative
from inspect_ai.model._model import Model, ModelAPI, get_model
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers.anthropic import (
    CONTEXT_MANAGEMENT,
    EDITS,
    EXTRA_BODY,
    _add_edit_compaction,
    _compaction_from_content_data,
    _compaction_from_message,
)
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.util import Limit, cost_limit, token_limit
from inspect_ai.util._limit import (
    LimitExceededError,
    record_model_cost,
    record_model_usage,
)


def _sample_messages() -> list[ChatMessage]:
    """Create a simple message list for testing."""
    return [
        ChatMessageSystem(content="System prompt", id="sys1"),
        ChatMessageUser(content="Hello", id="msg1"),
        ChatMessageAssistant(content="Hi there", id="msg2"),
        ChatMessageUser(content="How are you?", id="msg3"),
        ChatMessageAssistant(content="I'm doing well.", id="msg4"),
    ]


def test_add_edit_compaction_sets_high_trigger_default() -> None:
    """_add_edit_compaction sets high trigger for default context (200k)."""
    from typing import Any

    request: dict[str, Any] = {}
    betas: list[str] = []

    _add_edit_compaction(request, betas)

    # Verify trigger is set to 190k (just above Anthropic's 150k default)
    edits = request.get(EXTRA_BODY, {}).get(CONTEXT_MANAGEMENT, {}).get(EDITS, [])
    assert len(edits) == 1
    assert edits[0]["trigger"]["type"] == "input_tokens"
    assert edits[0]["trigger"]["value"] == 190_000


def test_add_edit_compaction_sets_high_trigger_1m_context() -> None:
    """_add_edit_compaction sets high trigger for 1M context."""
    from typing import Any

    request: dict[str, Any] = {}
    betas = ["context-1m-2025-08-07"]

    _add_edit_compaction(request, betas)

    # Verify trigger is set to 990k (just below 1M context limit)
    edits = request.get(EXTRA_BODY, {}).get(CONTEXT_MANAGEMENT, {}).get(EDITS, [])
    assert len(edits) == 1
    assert edits[0]["trigger"]["type"] == "input_tokens"
    assert edits[0]["trigger"]["value"] == 990_000


def test_add_edit_compaction_sets_high_trigger_1m_context_direct() -> None:
    """_add_edit_compaction sets high trigger when has_1mm_context=True (no beta)."""
    from typing import Any

    request: dict[str, Any] = {}
    betas: list[str] = []

    _add_edit_compaction(request, betas, has_1mm_context=True)

    # Verify trigger is set to 990k (just below 1M context limit)
    edits = request.get(EXTRA_BODY, {}).get(CONTEXT_MANAGEMENT, {}).get(EDITS, [])
    assert len(edits) == 1
    assert edits[0]["trigger"]["type"] == "input_tokens"
    assert edits[0]["trigger"]["value"] == 990_000


@pytest.mark.parametrize(
    "model_name,expected_trigger",
    [
        # 4.6 and later have the 1M context window
        ("claude-sonnet-4-5", 190_000),
        ("claude-haiku-4-5-20251001", 190_000),
        ("claude-sonnet-4-6", 990_000),
        ("claude-opus-4-6", 990_000),
        ("claude-opus-4-7", 990_000),
        ("claude-opus-4-8", 990_000),
        ("claude-sonnet-5", 990_000),
        ("claude-opus-5", 990_000),
        # a release the provider doesn't list is assumed to have it
        ("claude-sonnet-4-9", 990_000),
        ("claude-opus-4-9", 990_000),
        ("claude-saga-6", 990_000),
        ("some-other-model", 990_000),
    ],
)
async def test_replayed_compaction_trigger_follows_context_window(
    model_name: str, expected_trigger: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A history with a compaction block is sent with a trigger just under the model's window."""
    from typing import Any

    from inspect_ai.model._providers.anthropic import AnthropicAPI

    class Captured(Exception):
        def __init__(self, request: dict[str, Any]) -> None:
            self.request = request

    async def capture(request: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        raise Captured(request)

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    monkeypatch.setattr(api, "_perform_request_and_continuations", capture)
    compacted = ChatMessageAssistant(
        content=[
            ContentData(
                data={
                    "compaction_metadata": {
                        "type": "anthropic_compact",
                        "content": "summary",
                    }
                }
            )
        ]
    )
    with pytest.raises(Captured) as captured:
        await api.generate(
            input=[
                ChatMessageUser(content="Hello"),
                compacted,
                ChatMessageUser(content="And then?"),
            ],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
    request = captured.value.request
    edits = request[EXTRA_BODY][CONTEXT_MANAGEMENT][EDITS]
    assert edits[0]["trigger"]["value"] == expected_trigger


async def test_native_raises_not_implemented() -> None:
    """CompactionNative raises NotImplementedError on unsupported providers."""
    strategy = CompactionNative()
    model = get_model("mockllm/model")
    messages = _sample_messages()

    with pytest.raises(NotImplementedError):
        await strategy.compact(model, messages, [])


async def test_native_not_implemented_error_includes_token_count() -> None:
    """NotImplementedError message includes token count."""
    strategy = CompactionNative()
    model = get_model("mockllm/model")
    messages = _sample_messages()

    with pytest.raises(NotImplementedError, match=r"tokens"):
        await strategy.compact(model, messages, [])


async def test_native_not_implemented_error_survives_count_tokens_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Error message preserves base message even if count_tokens fails."""
    strategy = CompactionNative()
    model = get_model("mockllm/model")
    messages = _sample_messages()

    # Make count_tokens raise an error
    async def failing_count_tokens(input: object, config: object = None) -> int:
        raise RuntimeError("count_tokens failed")

    monkeypatch.setattr(model, "count_tokens", failing_count_tokens)

    with pytest.raises(NotImplementedError) as exc_info:
        await strategy.compact(model, messages, [])

    error_msg = str(exc_info.value)
    # Base error message should be preserved
    assert "not supported" in error_msg.lower() or len(error_msg) > 0
    # Should NOT have token count since counting failed
    assert "tokens" not in error_msg


@skip_if_no_openai
async def test_native_compaction_with_supported_model() -> None:
    """CompactionNative succeeds with a provider that supports native compaction."""
    strategy = CompactionNative()
    model = get_model("openai/gpt-5.3-codex")
    messages = _sample_messages()

    result, summary = await strategy.compact(model, messages, [])

    # Native compaction should return compacted messages
    assert len(result) > 0
    assert isinstance(result, list)

    # Native compaction returns None for the supplemental message
    assert summary is None


@skip_if_no_openai
async def test_native_compaction_dynamically_supported() -> None:
    strategy = CompactionNative()
    model = get_model("openai/gpt-6-luna")
    messages = _sample_messages()

    result, summary = await strategy.compact(model, messages, [])

    # Native compaction should work dynamically via the API
    assert len(result) > 0
    assert isinstance(result, list)

    # Native compaction returns None for the supplemental message
    assert summary is None


@pytest.mark.parametrize("budget", ["token", "cost"])
async def test_compact_refused_once_a_limit_is_reached(
    monkeypatch: pytest.MonkeyPatch, budget: str
) -> None:
    """`Model.compact()` raises a reached token or cost limit without calling the provider."""
    calls = 0

    async def compact(
        self: MockLLM,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        nonlocal calls
        calls += 1
        return input, None

    monkeypatch.setattr(MockLLM, "compact", compact)
    model = get_model("mockllm/model")
    limit: Limit
    if budget == "token":
        limit = token_limit(10)
    else:
        limit = cost_limit(0.01)

    with limit:
        if budget == "token":
            record_model_usage(ModelUsage(total_tokens=10))
        else:
            record_model_cost(0.01)
        with pytest.raises(LimitExceededError) as exc_info:
            await model.compact(_sample_messages(), [])

    assert calls == 0
    assert exc_info.value.source is limit


# --- Anthropic-specific tests ---


@skip_if_no_anthropic
async def test_anthropic_unsupported_model_raises_not_implemented() -> None:
    """Anthropic models that don't support compaction raise NotImplementedError."""
    # Use an older model that doesn't support compaction
    # This test verifies the BadRequestError -> NotImplementedError conversion
    config = GenerateConfig(max_tokens=4096)
    model = get_model("anthropic/claude-haiku-4-5", config=config)
    messages = _long_messages()  # Need enough tokens to pass minimum threshold

    # Direct call to the provider's compact method should raise NotImplementedError
    with pytest.raises(NotImplementedError):
        await model.api.compact(messages, [], model.config)


# --- _compaction_from_message tests ---


def test_compaction_from_message_finds_compaction_after_non_compaction_data() -> None:
    """Compaction block is found even when preceded by non-compaction ContentData."""
    non_compaction = ContentData(data={"other": "stuff"})
    compaction = ContentData(
        data={
            "compaction_metadata": {
                "type": "anthropic_compact",
                "content": "compacted-content-here",
            }
        }
    )
    message = ChatMessageAssistant(content=[non_compaction, compaction], id="msg1")

    result = _compaction_from_message(message)
    assert result is not None
    assert result["type"] == "compaction"
    assert result["content"] == "compacted-content-here"


def test_compaction_from_message_returns_none_for_no_compaction() -> None:
    """Returns None when message has no compaction ContentData."""
    message = ChatMessageAssistant(
        content=[
            ContentText(text="hello"),
            ContentData(data={"other": "stuff"}),
        ],
        id="msg1",
    )

    assert _compaction_from_message(message) is None


def test_compaction_from_message_returns_none_for_string_content() -> None:
    """Returns None when message content is a plain string."""
    message = ChatMessageAssistant(content="just a string", id="msg1")

    assert _compaction_from_message(message) is None


def test_compaction_from_content_data_with_none_content() -> None:
    """Returns BetaCompactionBlockParam with content=None when content key is None."""
    content = ContentData(
        data={
            "compaction_metadata": {
                "type": "anthropic_compact",
                "content": None,
            }
        }
    )

    result = _compaction_from_content_data(content)
    assert result is not None
    assert result["type"] == "compaction"
    assert result["content"] is None


@pytest.mark.parametrize("bad_content", [{"key": "val"}, [1, 2, 3], 42])
def test_compaction_from_content_data_with_non_string_content(
    bad_content: object,
) -> None:
    """Non-string content is treated as None with a warning, not coerced to string."""
    content = ContentData(
        data={
            "compaction_metadata": {
                "type": "anthropic_compact",
                "content": bad_content,  # type: ignore[dict-item]
            }
        }
    )

    result = _compaction_from_content_data(content)
    assert result is not None
    assert result["type"] == "compaction"
    assert result["content"] is None


def _long_messages() -> list[ChatMessage]:
    """Create a message list with enough tokens to meet the minimum compaction threshold.

    Anthropic requires minimum 50k tokens for compaction trigger.
    With trigger at 90%, we need ~56k tokens total.
    """
    # Each repetition is ~20 tokens, so 100 reps = ~2000 tokens per message
    long_text = (
        "This is a detailed explanation of various topics including science, "
        "mathematics, history, and philosophy. " * 100
    ).strip()
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="You are a helpful assistant.", id="sys1"),
    ]
    # 30 pairs * ~4000 tokens per pair = ~120k tokens (well above 56k minimum)
    for i in range(30):
        messages.append(ChatMessageUser(content=long_text, id=f"user_{i}"))
        messages.append(
            ChatMessageAssistant(content=f"Response {i}: {long_text}", id=f"asst_{i}")
        )
    # End with user message so API can respond
    messages.append(ChatMessageUser(content="Please continue.", id="final_user"))
    return messages


# --- Model.compact() input preparation ---


class _CaptureAPI(ModelAPI):
    """Records the messages it receives from both generate() and compact()."""

    def __init__(self, *, collapse: bool, replay_documents: bool) -> None:
        super().__init__("model")
        set_registry_info(self, RegistryInfo(type="modelapi", name="test"))
        self.generate_input: list[ChatMessage] | None = None
        self.compact_input: list[ChatMessage] | None = None
        self._collapse = collapse
        self._replay_documents = replay_documents

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        self.generate_input = input
        return ModelOutput.from_content("model", "ok")

    async def compact(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        self.compact_input = input
        return [ChatMessageUser(content="compacted")], None

    def collapse_user_messages(self) -> bool:
        return self._collapse

    def collapse_assistant_messages(self) -> bool:
        return self._collapse

    def tool_result_documents(self) -> bool:
        return self._replay_documents


def _consecutive_messages() -> list[ChatMessage]:
    return [
        ChatMessageUser(content="task"),
        ChatMessageAssistant(content="first"),
        ChatMessageAssistant(content="second"),
        ChatMessageUser(content="limit usage"),
        ChatMessageUser(content="please continue"),
    ]


def _document_tool_result() -> list[ChatMessage]:
    document = ContentDocument(document="data:application/pdf;base64,AAAA")
    return [ChatMessageTool(tool_call_id="doc", content=[document])]


def _dump(messages: list[ChatMessage] | None) -> list[dict[str, object]]:
    """Message contents without ids (collapsing and replay mint fresh ids)."""
    assert messages is not None
    return [message.model_dump(exclude={"id"}) for message in messages]


@pytest.mark.parametrize(
    ("make_messages", "collapse", "replay_documents", "expected_roles"),
    [
        pytest.param(
            _consecutive_messages,
            True,
            True,
            ["user", "assistant", "user"],
            id="collapse",
        ),
        pytest.param(
            _consecutive_messages,
            False,
            True,
            ["user", "assistant", "assistant", "user", "user"],
            id="no-collapse",
        ),
        pytest.param(
            _document_tool_result,
            False,
            False,
            ["tool", "user"],
            id="media-replay",
        ),
    ],
)
async def test_compact_prepares_input_like_generate(
    make_messages: Callable[[], list[ChatMessage]],
    collapse: bool,
    replay_documents: bool,
    expected_roles: list[str],
) -> None:
    """compact() sends the provider the same messages generate() does."""
    api = _CaptureAPI(collapse=collapse, replay_documents=replay_documents)
    model = Model(api, GenerateConfig())
    messages = make_messages()

    await model.generate(messages)
    await model.compact(messages, [])

    assert api.generate_input is not None
    assert [message.role for message in api.generate_input] == expected_roles
    assert _dump(api.compact_input) == _dump(api.generate_input)
