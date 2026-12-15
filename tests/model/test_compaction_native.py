"""Tests for the CompactionNative strategy."""

import json
from typing import Any, Sequence, cast

import anyio
import httpx2
import pytest
from tenacity import RetryError
from test_helpers.compaction import CompactRetryError, patch_compact
from test_helpers.utils import (
    no_flaky_retry,
    skip_if_no_anthropic,
    skip_if_no_openai,
)

from inspect_ai import Task, eval
from inspect_ai._sentinel._scope import ModelOrigin, sentinel_scope
from inspect_ai._util.constants import DEFAULT_LOG_MODEL_API_CALLS
from inspect_ai._util.content import ContentData, ContentText
from inspect_ai.dataset import Sample
from inspect_ai.event import CompactionEvent, Event, ModelEvent
from inspect_ai.log import EvalSample
from inspect_ai.log._recover._reconstruct import MessageAccumulator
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
)
from inspect_ai.model._compaction._compaction import compaction
from inspect_ai.model._compaction.auto import CompactionAuto
from inspect_ai.model._compaction.edit import CompactionEdit
from inspect_ai.model._compaction.native import CompactionNative
from inspect_ai.model._compaction.types import CompactionStrategy
from inspect_ai.model._model import (
    CompactionNotApplied,
    CompactionResponseUnusable,
    get_model,
)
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
from inspect_ai.util import Limit, _concurrency, cost_limit, token_limit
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


# --- ModelEvent recording for native compaction ---


def _model_events(events: Sequence[Event]) -> list[ModelEvent]:
    return [e for e in events if isinstance(e, ModelEvent)]


def test_native_compaction_records_a_model_event_per_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each compaction logs one ModelEvent; model events sum to the sample's usage."""
    patch_compact(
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
    for event in compactions:
        assert event.pending is None
        assert event.error is None
        assert event.role == "compactor"
        assert event.completed is not None
        assert event.working_time is not None
        assert event.output.time is not None
        # what the provider returned is not an assistant turn
        assert event.output.empty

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
    calls = patch_compact(
        monkeypatch,
        [ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)],
        fail=[CompactRetryError("rate limited")],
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
    assert failed.output.empty
    assert succeeded.error is None
    assert succeeded.output.usage == usage


@pytest.mark.parametrize("max_transient_retries", [0, 1])
async def test_native_compaction_transient_retry_limit(
    monkeypatch: pytest.MonkeyPatch, max_transient_retries: int
) -> None:
    """The transient limit alone stops compaction: the total is unlimited."""
    calls = patch_compact(
        monkeypatch,
        [ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)],
        fail=[CompactRetryError("server error")],
    )
    init_transcript(Transcript())
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(max_transient_retries=max_transient_retries),
        memoize=False,
    )
    if max_transient_retries == 0:
        with pytest.raises(RetryError):
            await model.compact(_sample_messages(), [])
        assert len(calls) == 1
    else:
        await model.compact(_sample_messages(), [])
        assert len(calls) == 2


async def test_native_compaction_takes_only_the_transient_limit_at_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While compaction waits for a connection, a new total limit applies and a new transient limit doesn't."""
    calls = patch_compact(
        monkeypatch,
        [ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)],
        fail=[CompactRetryError("server error")],
    )
    waiting = anyio.Event()
    proceed = anyio.Event()
    original = _concurrency.get_or_create_semaphore

    async def delayed(*args: Any, **kwargs: Any) -> Any:
        waiting.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(_concurrency, "get_or_create_semaphore", delayed)
    init_transcript(Transcript())
    model = get_model(
        "mockllm/model", config=GenerateConfig(max_retries=0), memoize=False
    )
    async with anyio.create_task_group() as tg:
        tg.start_soon(model.compact, _sample_messages(), [])
        await waiting.wait()
        model.config.max_retries = 1
        model.config.max_transient_retries = 0
        proceed.set()

    assert len(calls) == 2
    failed, _ = _model_events(transcript().events)
    assert failed.config.max_transient_retries is None


@pytest.mark.parametrize(
    ("max_retries", "max_transient_retries", "timeout", "calls"),
    [
        # without a transient limit, the model's three retries apply
        (0, None, None, 2),
        # with one, the eval's total of zero wins over the model's three
        (0, 0, None, 1),
        (0, 1, None, 1),
        # the role has no transient limit of its own and inherits the eval's
        (None, 0, None, 1),
        (None, 1, None, 2),
        # the eval's timeout of zero wins over the model's, with retries left
        (None, 5, 0, 1),
    ],
)
def test_native_compaction_takes_the_eval_transient_retry_limit(
    monkeypatch: pytest.MonkeyPatch,
    max_retries: int | None,
    max_transient_retries: int | None,
    timeout: int | None,
    calls: int,
) -> None:
    """With a transient limit, compaction takes its limits from the eval, not the model."""
    compact_calls = patch_compact(
        monkeypatch,
        [ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)],
        fail=[CompactRetryError("server error")],
    )

    @solver
    def compact() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await get_model(role="compactor").compact(state.messages, [])
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="hi")], solver=compact()),
        model="mockllm/model",
        model_roles={
            "compactor": get_model(
                "mockllm/model",
                config=GenerateConfig(max_retries=3, timeout=600),
                memoize=False,
            )
        },
        max_retries=max_retries,
        max_transient_retries=max_transient_retries,
        timeout=timeout,
    )[0]

    assert len(compact_calls) == calls
    assert log.status == ("success" if calls == 2 else "error")


async def test_native_compaction_failure_records_error_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compaction that fails without a retry logs its event with the error."""
    patch_compact(monkeypatch, [], fail=[RuntimeError("provider failed")])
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


# --- CompactionEvent links to its ModelEvents ---


def _compaction_events(events: Sequence[Event]) -> list[CompactionEvent]:
    return [e for e in events if isinstance(e, CompactionEvent)]


def _by_id(events: Sequence[Event], ids: object) -> list[ModelEvent]:
    """The ModelEvents `ids` (a CompactionEvent's `model_events`) resolve to."""
    assert isinstance(ids, list)
    found = {e.uuid: e for e in _model_events(events)}
    return [found[id] for id in ids]


@pytest.mark.parametrize("retried", [False, True])
async def test_compaction_event_links_its_model_events(
    monkeypatch: pytest.MonkeyPatch, retried: bool
) -> None:
    """The CompactionEvent lists every attempt's ModelEvent, failed ones included."""
    usage = ModelUsage(input_tokens=5, output_tokens=5, total_tokens=10)
    patch_compact(
        monkeypatch,
        [usage],
        fail=[CompactRetryError("rate limited")] if retried else [],
    )
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    handler = compaction(CompactionNative(threshold=1_000_000), prefix=[], model=model)
    await handler.compact_input(_sample_messages(), force=True)

    events = transcript().events
    (event,) = _compaction_events(events)
    assert event.metadata is not None
    linked = _by_id(events, event.metadata["model_events"])
    assert linked == _model_events(events)
    assert [e.error is not None for e in linked] == (
        [True, False] if retried else [False]
    )
    assert linked[-1].output.usage == usage
    assert "error" not in event.metadata


async def test_auto_fallback_compaction_event_links_native_and_summary_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fallback links the failed native attempt and the summary's generate."""
    patch_compact(monkeypatch, [], fail=[NotImplementedError("no native here")])
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    handler = compaction(CompactionAuto(threshold=1_000_000), prefix=[], model=model)
    await handler.compact_input(_sample_messages(), force=True)

    events = transcript().events
    (event,) = _compaction_events(events)
    assert event.metadata is not None
    assert "no native here" in event.metadata["fallback_reason"]
    native, summary = _by_id(events, event.metadata["model_events"])
    assert native.error is not None and "no native here" in native.error
    assert native.output.empty
    assert summary.error is None
    assert not summary.output.empty
    assert native.origin == summary.origin == "compaction"


async def test_auto_falls_back_on_an_unusable_native_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A billed response with no compaction falls back, its usage counted once.

    The error is a `ValueError` (as from OpenAI), not a `NotImplementedError`.
    """
    usage = ModelUsage(input_tokens=8, output_tokens=2, total_tokens=10)
    patch_compact(
        monkeypatch,
        [],
        fail=[CompactionResponseUnusable("no compaction item", usage)],
    )
    init_transcript(Transcript())
    model = get_model("mockllm/model", memoize=False)
    handler = compaction(CompactionAuto(threshold=1_000_000), prefix=[], model=model)
    with token_limit(1_000_000) as limit:
        await handler.compact_input(_sample_messages(), force=True)

    events = transcript().events
    (event,) = _compaction_events(events)
    assert event.metadata is not None
    assert "error" not in event.metadata
    assert "no compaction item" in event.metadata["fallback_reason"]
    native, summary = _by_id(events, event.metadata["model_events"])
    assert native.error is not None and native.output.usage == usage
    assert summary.error is None
    summary_tokens = summary.output.usage.total_tokens if summary.output.usage else 0
    assert limit.usage == usage.total_tokens + summary_tokens


async def test_failed_compaction_logs_a_compaction_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compaction that fails outright is logged, then the error propagates."""
    patch_compact(monkeypatch, [], fail=[RuntimeError("provider failed")])
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    handler = compaction(CompactionNative(threshold=1_000_000), prefix=[], model=model)
    messages = _sample_messages()
    with pytest.raises(RuntimeError, match="provider failed"):
        await handler.compact_input(messages, force=True)

    events = transcript().events
    (event,) = _compaction_events(events)
    assert event.metadata is not None
    assert "provider failed" in event.metadata["error"]
    assert event.metadata["strategy"] == "CompactionNative"
    assert event.metadata["trigger"] == "forced"
    assert "messages_after" not in event.metadata
    assert event.tokens_before is not None and event.tokens_after is None
    (failed,) = _by_id(events, event.metadata["model_events"])
    assert failed.error is not None and "provider failed" in failed.error

    # the handler's input is unchanged: the next call passes it through
    compacted, _ = await handler.compact_input(messages)
    assert [m.id for m in compacted] == [m.id for m in messages]


async def test_failure_after_the_strategy_leaves_the_handler_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure counting the compacted input logs a failed compaction and changes nothing.

    The native call succeeded, but the handler's input, processed messages and
    token baseline stay as they were, so the next call behaves as before.
    """
    patch_compact(
        monkeypatch, [ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)]
    )
    init_transcript(Transcript())
    model = get_model("mockllm/model", memoize=False)
    counted: list[list[str | None]] = []

    async def count_tokens(
        input: str | list[ChatMessage], config: GenerateConfig | None = None
    ) -> int:
        ids: list[str | None] = (
            [m.id for m in input] if isinstance(input, list) else [None]
        )
        counted.append(ids)
        compacted = isinstance(input, list) and any(
            isinstance(m.content, list) and isinstance(m.content[0], ContentData)
            for m in input
        )
        # the strategy's own count of its output succeeds; the handler's
        # count of its final input fails
        if compacted and sum(ids == c for c in counted) == 2:
            raise RuntimeError("token-count backend unavailable")
        return 10

    monkeypatch.setattr(model, "count_tokens", count_tokens)
    handler = compaction(CompactionNative(threshold=1000), prefix=[], model=model)

    # establish the handler's input and a token baseline
    messages = _sample_messages()
    first, _ = await handler.compact_input(messages)
    await handler.record_output(
        first,
        ModelOutput(
            model="mockllm/model",
            usage=ModelUsage(input_tokens=50, output_tokens=1, total_tokens=51),
        ),
    )

    with pytest.raises(RuntimeError, match="token-count backend unavailable"):
        await handler.compact_input(messages, force=True)

    events = transcript().events
    (failed,) = _compaction_events(events)
    assert failed.metadata is not None
    assert "token-count backend unavailable" in failed.metadata["error"]
    assert failed.tokens_after is None
    (native,) = _by_id(events, failed.metadata["model_events"])
    assert native.error is None and native.output.usage is not None

    # the next call sees the handler as it was: its input plus the new
    # message, with only the new message counted against the baseline
    added = ChatMessageUser(content="And then?")
    counted.clear()
    after, _ = await handler.compact_input([*messages, added])
    assert [m.id for m in after] == [m.id for m in [*first, added]]
    assert counted == [[added.id]]


@pytest.mark.parametrize("fails", [False, True], ids=["compacted", "not-applied"])
async def test_compaction_in_a_final_scope_keeps_the_scope_origin(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Inside a scorer's final scope the event's origin stays "scorer".

    The link finds it, and log recovery still takes the generation before it
    as the conversation and the output.
    """
    usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    patch_compact(
        monkeypatch,
        [usage],
        fail=[CompactionNotApplied("nothing compacted", usage)] if fails else None,
    )
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    generated = await model.generate(_sample_messages())
    handler = compaction(CompactionNative(threshold=1_000_000), prefix=[], model=model)
    with sentinel_scope("scorer", final=True):
        if fails:
            with pytest.raises(NotImplementedError, match="nothing compacted"):
                await handler.compact_input(_sample_messages(), force=True)
        else:
            await handler.compact_input(_sample_messages(), force=True)

    events = transcript().events
    (event,) = _compaction_events(events)
    assert event.metadata is not None
    assert ("error" in event.metadata) is fails
    (linked,) = _by_id(events, event.metadata["model_events"])
    assert linked.origin == "scorer"
    assert linked.output.empty and linked.output.usage == usage

    accumulator = MessageAccumulator()
    accumulator.process_events(list(events))
    messages, output = accumulator.result()
    assert output.completion == generated.completion
    assert messages[-1].text == generated.completion


@pytest.mark.parametrize(
    "outcome,origin",
    [
        ("compacted", "compaction"),
        ("retried", "compaction"),
        ("not-applied", "compaction"),
        ("compacted", "scorer"),
    ],
)
async def test_live_acp_shows_no_assistant_message_for_compaction(
    monkeypatch: pytest.MonkeyPatch, outcome: str, origin: ModelOrigin
) -> None:
    """The live ACP stream sends nothing for a compaction request.

    Events go through the mapper as the transcript emits them, pending then
    complete, as the live router does. The event has no message from its
    first emission, so no pending assistant message opens for it.
    """
    from inspect_ai.agent._acp.event_mapping import ReplayTranscriptor
    from inspect_ai.agent._acp.tui.state import MessageGroup, SessionState

    usage = ModelUsage(input_tokens=8, output_tokens=2, total_tokens=10)
    failures: dict[str, list[Exception] | None] = {
        "compacted": None,
        "retried": [CompactRetryError("overloaded")],
        "not-applied": [CompactionNotApplied("nothing compacted", usage)],
    }
    fail = failures[outcome]
    patch_compact(monkeypatch, [usage], fail=fail)
    init_transcript(Transcript())
    mapper = ReplayTranscriptor("session")
    state = SessionState()
    phases: list[tuple[str, bool]] = []

    def receive(event: Event) -> None:
        if isinstance(event, ModelEvent) and event.uuid is not None:
            phases.append((event.uuid, event.pending is True))
        for notification in mapper.process(event):
            state.consume(notification)

    def assistant_groups() -> list[MessageGroup]:
        return [
            item
            for item in state.items
            if isinstance(item, MessageGroup) and item.role == "assistant"
        ]

    unsubscribe = transcript()._subscribe(receive)
    try:
        model = get_model("mockllm/model")
        await model.generate(_sample_messages())
        groups = assistant_groups()
        assert len(groups) == 1
        with sentinel_scope(origin, final=True):
            if outcome == "not-applied":
                with pytest.raises(NotImplementedError):
                    await model.compact(_sample_messages(), [])
            else:
                await model.compact(_sample_messages(), [])
    finally:
        unsubscribe()

    requests = [
        e
        for e in transcript().events
        if isinstance(e, ModelEvent) and e.origin == origin
    ]
    assert len(requests) == (2 if outcome == "retried" else 1)
    # each request reached the mapper while pending and again when complete
    for request in requests:
        assert (request.uuid, True) in phases
        assert (request.uuid, False) in phases
    assert assistant_groups() == groups
    assert not groups[0].pending


async def test_compaction_without_model_calls_links_none() -> None:
    """Edit compaction makes no model call, so its event has no `model_events`."""
    init_transcript(Transcript())
    model = get_model("mockllm/model")
    handler = compaction(CompactionEdit(threshold=1_000_000), prefix=[], model=model)
    await handler.compact_input(_sample_messages(), force=True)

    (event,) = _compaction_events(transcript().events)
    assert event.metadata is not None
    assert "model_events" not in event.metadata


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


def _anthropic_model(
    content: list[dict[str, Any]],
    requests: list[dict[str, Any]],
    preceded_by: Sequence[list[dict[str, Any]]] = (),
) -> Model:
    """An Anthropic model whose responses hold `content` (100 in, 10 out).

    The first responses hold the contents of `preceded_by`, in order.
    """

    def respond(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/count_tokens"):
            return httpx2.Response(200, json={"input_tokens": 100}, request=request)
        requests.append(json.loads(request.content))
        n = len(requests) - 1
        body = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": preceded_by[n] if n < len(preceded_by) else content,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }
        return httpx2.Response(200, json=body, request=request)

    return get_model(
        "anthropic/claude-sonnet-4-6",
        api_key="test",
        base_url="http://test",
        config=GenerateConfig(max_tokens=64),
        streaming=False,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        memoize=False,
    )


async def test_anthropic_compaction_event_records_request_and_response() -> None:
    """The compaction's ModelEvent holds the raw request and response."""
    requests: list[dict[str, Any]] = []
    model = _anthropic_model([{"type": "compaction", "content": "Summary."}], requests)
    init_transcript(Transcript())
    async with model:
        compacted, usage = await model.compact(
            [ChatMessageUser(content="Hello")], [], instructions="be brief"
        )

    assert _compaction_from_message(cast(ChatMessageAssistant, compacted[0]))
    (event,) = _model_events(transcript().events)
    assert event.origin == "compaction"
    assert event.output.empty
    assert event.output.usage == usage
    assert usage is not None and usage.input_tokens == 100
    assert event.call is not None and event.call.response is not None
    request = cast(dict[str, Any], event.call.request)
    response = cast(dict[str, Any], event.call.response)
    context_management = request["extra_body"]["context_management"]
    (edit,) = context_management["edits"]
    assert edit["type"] == "compact_20260112"
    assert edit["instructions"] == "be brief"
    assert response["content"][0]["type"] == "compaction"
    assert requests[0]["context_management"] == context_management


@pytest.mark.parametrize(
    "content,error",
    [
        ([{"type": "text", "text": "Ordinary response"}], "did not trigger"),
        ([{"type": "compaction", "content": None}], "failed to compact"),
    ],
)
async def test_anthropic_compaction_not_applied_records_its_usage(
    content: list[dict[str, Any]], error: str
) -> None:
    """A billed response holding no usable compaction counts its usage once."""
    model = _anthropic_model(content, [])
    init_transcript(Transcript())
    async with model:
        with token_limit(1000) as limit:
            with pytest.raises(NotImplementedError, match=error):
                await model.compact([ChatMessageUser(content="Hello")], [])

    (event,) = _model_events(transcript().events)
    assert event.error is not None and error in event.error
    assert event.output.empty
    usage = event.output.usage
    assert usage is not None
    assert (usage.input_tokens, usage.output_tokens) == (100, 10)
    assert event.call is not None and event.call.response is not None
    response = cast(dict[str, Any], event.call.response)
    assert response["usage"]["input_tokens"] == 100
    assert limit.usage == usage.total_tokens


@pytest.mark.parametrize("logging", ["errors-only", "allowance-used"])
@pytest.mark.parametrize(
    "content,error",
    [
        ([{"type": "text", "text": "Ordinary response"}], "did not trigger"),
        ([{"type": "compaction", "content": None}], "failed to compact"),
    ],
)
async def test_anthropic_compaction_not_applied_keeps_its_call(
    content: list[dict[str, Any]], error: str, logging: str
) -> None:
    """A billed response holding no usable compaction is logged as an error call.

    Its request and response are kept with errors-only logging
    (`log_model_api=False`) and after the default allowance of logged calls
    is used up (here by successful compactions).
    """
    compacted = [{"type": "compaction", "content": "Summary."}]
    succeeded = 0 if logging == "errors-only" else DEFAULT_LOG_MODEL_API_CALLS
    model = _anthropic_model(content, [], preceded_by=[compacted] * succeeded)
    init_transcript(
        Transcript(log_model_api=False if logging == "errors-only" else None)
    )
    async with model:
        for _ in range(succeeded):
            await model.compact([ChatMessageUser(content="Hello")], [])
        with pytest.raises(NotImplementedError, match=error):
            await model.compact([ChatMessageUser(content="Hello")], [])

    *ok, failed = _model_events(transcript().events)
    assert len(ok) == succeeded
    assert all(e.error is None and e.call is not None for e in ok)
    assert failed.error is not None and error in failed.error
    assert failed.call is not None and failed.call.error
    request = cast(dict[str, Any], failed.call.request)
    assert request["extra_body"]["context_management"]
    response = cast(dict[str, Any], failed.call.response)
    assert [c["type"] for c in response["content"]] == [c["type"] for c in content]
    assert response["usage"]["input_tokens"] == 100


async def test_anthropic_auto_fallback_counts_both_calls_once() -> None:
    """The native call that did not trigger and the summary both count, once each."""
    model = _anthropic_model([{"type": "text", "text": "Summary of work."}], [])
    init_transcript(Transcript())
    async with model:
        with token_limit(10_000) as limit:
            handler = compaction(
                CompactionAuto(threshold=1_000_000), prefix=[], model=model
            )
            await handler.compact_input(_sample_messages(), force=True)

    events = transcript().events
    (event,) = _compaction_events(events)
    assert event.metadata is not None
    native, summary = _by_id(events, event.metadata["model_events"])
    assert native.error is not None and "did not trigger" in native.error
    assert summary.error is None

    def tokens(e: ModelEvent) -> int:
        assert e.output.usage is not None
        return e.output.usage.total_tokens

    assert limit.usage == tokens(native) + tokens(summary)


# --- live provider tests: the events and usage of a real compaction ---

# the eval's retry limits bound each request; this bounds the whole test
_LIVE_TIMEOUT = pytest.mark.timeout(600)


def _compact_in_eval(
    model: str, strategy: CompactionStrategy, messages: list[ChatMessage]
) -> EvalSample:
    """Run one forced compaction of `messages` as a sample's only model work."""

    @solver
    def compact_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            handler = compaction(strategy, prefix=[], model=get_model())
            await handler.compact_input(messages, force=True)
            return state

        return solve

    # paid requests: bound each one (and its retries) so a provider error can't
    # loop; the tests' timeout marker bounds the whole run
    log = eval(
        Task(dataset=[Sample(input="hi")], solver=compact_once()),
        model=model,
        max_retries=2,
        timeout=240,
        attempt_timeout=120,
    )[0]
    assert log.status == "success", log.error
    assert log.samples
    return log.samples[0]


def _compaction_calls(sample: EvalSample) -> tuple[CompactionEvent, list[ModelEvent]]:
    """The sample's one compaction and the model calls it links, checked against the sample.

    The linked calls are the sample's only model events, each a completed
    compaction request with its usage and raw call, and together they
    account for all of the sample's model usage.
    """
    (event,) = _compaction_events(sample.events)
    assert event.metadata is not None
    assert "error" not in event.metadata
    calls = _by_id(sample.events, event.metadata["model_events"])
    assert calls == _model_events(sample.events)
    usages: list[ModelUsage] = []
    for call in calls:
        assert call.origin == "compaction"
        assert call.pending is None
        assert call.call is not None
        assert call.call.request and call.call.response
        assert call.output.usage is not None and call.output.usage.total_tokens > 0
        usages.append(call.output.usage)
    (usage,) = sample.model_usage.values()
    assert usage.input_tokens == sum(u.input_tokens for u in usages)
    assert usage.output_tokens == sum(u.output_tokens for u in usages)
    assert usage.total_tokens == sum(u.total_tokens for u in usages)
    return event, calls


@_LIVE_TIMEOUT
@no_flaky_retry
@skip_if_no_openai
def test_openai_live_native_compaction_logs_its_request() -> None:
    sample = _compact_in_eval(
        "openai/gpt-5.4-mini", CompactionNative(), _sample_messages()
    )
    event, (request,) = _compaction_calls(sample)
    assert request.error is None
    assert request.output.empty
    assert event.tokens_after is not None


@_LIVE_TIMEOUT
@no_flaky_retry
@skip_if_no_anthropic
def test_anthropic_live_native_compaction_logs_its_request() -> None:
    # just over Anthropic's 50k-token minimum, so compaction triggers
    sample = _compact_in_eval(
        "anthropic/claude-haiku-5-5", CompactionNative(), _long_messages(pairs=10)
    )
    event, (request,) = _compaction_calls(sample)
    assert request.error is None
    assert request.output.empty
    assert request.call is not None
    request_body = cast(dict[str, Any], request.call.request)
    (edit,) = request_body["extra_body"]["context_management"]["edits"]
    assert edit["type"] == "compact_20260112"
    assert event.tokens_after is not None


@_LIVE_TIMEOUT
@no_flaky_retry
@skip_if_no_anthropic
def test_anthropic_live_auto_falls_back_when_compaction_does_not_trigger() -> None:
    """A billed native call that did not trigger counts its usage; the summary follows."""
    # short, and ending with a user message (no assistant prefill)
    messages = _sample_messages() + [ChatMessageUser(content="Please continue.")]
    sample = _compact_in_eval("anthropic/claude-haiku-5-5", CompactionAuto(), messages)
    event, (native, summary) = _compaction_calls(sample)
    assert native.error is not None and "did not trigger" in native.error
    assert native.output.empty
    assert summary.error is None
    assert not summary.output.empty
    assert event.metadata is not None
    assert event.metadata["strategy_applied"] == "CompactionSummary"
    assert "did not trigger" in event.metadata["fallback_reason"]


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


def _long_messages(pairs: int = 30) -> list[ChatMessage]:
    """Create a message list with enough tokens to meet the minimum compaction threshold.

    Anthropic requires minimum 50k tokens for compaction trigger.
    With trigger at 90%, we need ~56k tokens total. Each pair is about 5.8k
    tokens for Claude: 10 pairs are about 58k.
    """
    # Each repetition is ~20 tokens, so 100 reps = ~2000 tokens per message
    long_text = (
        "This is a detailed explanation of various topics including science, "
        "mathematics, history, and philosophy. " * 100
    ).strip()
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="You are a helpful assistant.", id="sys1"),
    ]
    for i in range(pairs):
        messages.append(ChatMessageUser(content=long_text, id=f"user_{i}"))
        messages.append(
            ChatMessageAssistant(content=f"Response {i}: {long_text}", id=f"asst_{i}")
        )
    # End with user message so API can respond
    messages.append(ChatMessageUser(content="Please continue.", id="final_user"))
    return messages
