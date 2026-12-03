"""Tests for the CompactionNative strategy."""

from typing import Sequence

import anyio
import pytest
from test_helpers.utils import skip_if_no_anthropic, skip_if_no_openai

from inspect_ai import Task, eval
from inspect_ai._util.content import ContentData, ContentText
from inspect_ai.dataset import Sample
from inspect_ai.event import Event, ModelEvent
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    ModelUsage,
)
from inspect_ai.model._compaction.auto import CompactionAuto
from inspect_ai.model._compaction.native import CompactionNative
from inspect_ai.model._model import _compaction_output, get_model
from inspect_ai.model._providers.anthropic import (
    CONTEXT_MANAGEMENT,
    EDITS,
    EXTRA_BODY,
    _add_edit_compaction,
    _compaction_from_content_data,
    _compaction_from_message,
)
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import ToolInfo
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


# --- ModelEvent recording for native compaction ---


class _CompactRetryError(Exception):
    pass


def _compacted(n: int) -> list[ChatMessage]:
    """A provider's compacted context: its artifact plus a prompt it adds itself."""
    return [
        ChatMessageAssistant(
            content=[ContentData(data={"compaction": n})], source="generate"
        ),
        ChatMessageUser(content="Please continue working."),
    ]


def _patch_compact(
    monkeypatch: pytest.MonkeyPatch,
    usages: list[ModelUsage | None],
    fail: list[Exception] | None = None,
) -> list[int]:
    """Patch `MockLLM.compact` to raise `fail` in turn, then return `usages` in turn."""
    calls: list[int] = []
    failures = list(fail or [])
    successes = list(usages)

    async def compact(
        self: MockLLM,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        calls.append(len(calls))
        if failures:
            raise failures.pop(0)
        return _compacted(len(calls)), successes.pop(0)

    async def short_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(MockLLM, "compact", compact)
    monkeypatch.setattr(
        MockLLM, "should_retry", lambda self, ex: isinstance(ex, _CompactRetryError)
    )
    monkeypatch.setattr("inspect_ai.model._retry._sleep", short_sleep)
    return calls


def _model_events(events: Sequence[Event]) -> list[ModelEvent]:
    return [e for e in events if isinstance(e, ModelEvent)]


def test_native_compaction_records_a_model_event_per_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each compaction logs one ModelEvent; model events sum to the sample's usage."""
    _patch_compact(
        monkeypatch,
        [
            ModelUsage(input_tokens=100, output_tokens=10, total_tokens=110),
            ModelUsage(input_tokens=200, output_tokens=20, total_tokens=220),
        ],
    )

    @solver
    def generate_and_compact() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            model = get_model(role="compactor")
            for _ in range(2):
                await model.generate(state.messages)
                await model.compact(state.messages, [])
            await model.generate(state.messages)
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="hi")], solver=generate_and_compact()),
        model="mockllm/model",
        model_roles={"compactor": "mockllm/model"},
    )[0]
    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]

    events = _model_events(sample.events)
    compactions = [e for e in events if e.origin == "compaction"]
    generations = [e for e in events if e.origin != "compaction"]
    assert len(compactions) == 2
    assert len(generations) == 3

    # each event records its own call's usage, in order
    assert [e.output.usage for e in compactions] == [
        ModelUsage(input_tokens=100, output_tokens=10, total_tokens=110),
        ModelUsage(input_tokens=200, output_tokens=20, total_tokens=220),
    ]
    for n, event in enumerate(compactions, start=1):
        assert event.pending is None
        assert event.error is None
        assert event.role == "compactor"
        assert event.completed is not None
        assert event.working_time is not None
        # the provider's compacted content, not the prompt it added
        assert event.output.message.content == [ContentData(data={"compaction": n})]

    # usage is counted once: the model events account for all of it
    def event_tokens(e: ModelEvent) -> int:
        return e.output.usage.total_tokens if e.output.usage else 0

    total = sum(event_tokens(e) for e in events)
    assert sample.model_usage["mockllm/model"].total_tokens == total
    assert sample.role_usage["compactor"].total_tokens == total


async def test_native_compaction_retry_records_each_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retried compaction logs a failed and a completed event, and counts usage once."""
    calls = _patch_compact(
        monkeypatch,
        [ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)],
        fail=[_CompactRetryError("rate limited")],
    )
    init_transcript(Transcript())
    with token_limit(1000) as limit:
        model = get_model("mockllm/model")
        _, usage = await model.compact(_sample_messages(), [])

    assert len(calls) == 2
    assert usage == ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)
    assert limit.usage == 10

    failed, succeeded = _model_events(transcript().events)
    assert failed.origin == succeeded.origin == "compaction"
    assert failed.pending is None
    assert failed.error is not None and "rate limited" in failed.error
    assert failed.output.usage is None
    assert succeeded.error is None
    assert succeeded.output.usage == usage


async def test_native_compaction_failure_records_error_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compaction that fails without a retry logs its event with the error."""
    _patch_compact(monkeypatch, [], fail=[RuntimeError("provider failed")])
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    with pytest.raises(RuntimeError, match="provider failed"):
        await model.compact(_sample_messages(), [])

    (event,) = _model_events(transcript().events)
    assert event.origin == "compaction"
    assert event.pending is None
    assert event.error is not None and "provider failed" in event.error


async def test_cancelled_native_compaction_completes_its_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compaction cancelled mid-call leaves no pending event behind."""
    started = anyio.Event()

    async def compact(
        self: MockLLM,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        started.set()
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    monkeypatch.setattr(MockLLM, "compact", compact)
    init_transcript(Transcript())
    model = get_model("mockllm/model")

    async with anyio.create_task_group() as tg:

        async def run() -> None:
            await model.compact(_sample_messages(), [])

        tg.start_soon(run)
        await started.wait()
        tg.cancel_scope.cancel()

    (event,) = _model_events(transcript().events)
    assert event.pending is None
    assert event.error is not None and "cancelled" in event.error


async def test_unsupported_native_compaction_records_no_event() -> None:
    """A provider without native compaction makes no request, so logs no event."""
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    with pytest.raises(NotImplementedError):
        await model.compact(_sample_messages(), [])
    assert _model_events(transcript().events) == []


async def test_auto_fallback_logs_only_the_summary_generate() -> None:
    """CompactionAuto's native attempt on an unsupported provider logs no event."""
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    await CompactionAuto().compact(model, _sample_messages(), [])

    (event,) = _model_events(transcript().events)
    assert event.origin == "compaction"
    assert event.error is None


def test_compaction_output_keeps_provider_content() -> None:
    """The event output gathers content the provider returned, in order."""
    usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    compacted: list[ChatMessage] = [
        ChatMessageUser(
            content=[ContentData(data={"compaction_metadata": {}})], source="generate"
        ),
        ChatMessageUser(content="kept user turn", source="generate"),
        ChatMessageAssistant(content="", source="generate"),
        ChatMessageUser(content="Please continue working."),
    ]
    output = _compaction_output("mockllm/model", compacted, usage)
    assert output.usage is usage
    assert output.message.content == [
        ContentData(data={"compaction_metadata": {}}),
        ContentText(text="kept user turn"),
    ]

    # a provider that marks no message as returned keeps all of them
    unmarked: list[ChatMessage] = [ChatMessageUser(content="summary")]
    output = _compaction_output("mockllm/model", unmarked, None)
    assert output.message.content == [ContentText(text="summary")]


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
