import contextlib
import os
from pathlib import Path
from typing import Any, Generator

import anyio
import pytest
from test_helpers.limits import generate_with_retry_boundary, priced_models

from inspect_ai import Task, eval
from inspect_ai.agent import Agent, AgentState, agent, run
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent, SampleLimitEvent
from inspect_ai.log._samples import _active_model_event
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
    StreamEvent,
    StreamTextEvent,
    get_model,
)
from inspect_ai.model._model import Model
from inspect_ai.model._model_data.model_data import ModelCost, ModelInfo
from inspect_ai.model._model_info import clear_model_info_cache, set_model_info
from inspect_ai.model._providers import mockllm
from inspect_ai.model._stream import report_model_stream_delta
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.util._limit import (
    LimitExceededError,
    UnmeteredCallError,
    check_cost_limit,
    check_usage_reported,
    cost_limit,
    record_model_cost,
    record_model_usage,
    record_turn,
    suspend_cost_limit,
    suspend_limits,
    suspend_token_limit,
    token_limit,
    turn_limit,
    under_cost_limit,
    usage_reported,
)


def test_can_record_model_cost_with_no_active_limits() -> None:
    record_model_cost(1.0)


def test_can_check_cost_limit_with_no_active_limits() -> None:
    check_cost_limit()


def test_validates_limit_parameter() -> None:
    with pytest.raises(ValueError):
        cost_limit(-1.0)


def test_can_create_with_none_limit() -> None:
    with cost_limit(None):
        _consume_cost(10.0)


def test_can_create_with_zero_limit() -> None:
    with cost_limit(0):
        pass


def test_does_not_raise_error_when_limit_not_exceeded() -> None:
    _consume_cost(10.0)

    with cost_limit(10.0):
        _consume_cost(10.0)


def test_raises_error_when_limit_exceeded() -> None:
    with cost_limit(0.01) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            _consume_cost(0.02)

    assert exc_info.value.type == "cost"
    assert exc_info.value.value == 0.02
    assert exc_info.value.limit == 0.01
    assert exc_info.value.source is limit


def test_raises_error_when_limit_exceeded_incrementally() -> None:
    with cost_limit(0.01):
        _consume_cost(0.005)
        with pytest.raises(LimitExceededError):
            _consume_cost(0.006)


def test_can_get_and_update_limit_value() -> None:
    limit = cost_limit(0.01)
    assert limit.limit == 0.01

    with limit:
        _consume_cost(0.005)

        limit.limit = 0.02
        _consume_cost(0.015)

        limit.limit = 0.01

        with pytest.raises(LimitExceededError):
            check_cost_limit()

        limit.limit = None
        _consume_cost(5.0)

    assert limit.limit is None


def test_can_get_usage() -> None:
    limit = cost_limit(1.0)
    assert limit.usage == 0

    with limit:
        _consume_cost(0.5)
        assert limit.usage == 0.5

    assert limit.usage == 0.5


def test_stacking_cost_limits() -> None:
    outer = cost_limit(0.05)
    inner = cost_limit(0.01)

    with outer:
        _consume_cost(0.005)
        with inner:
            with pytest.raises(LimitExceededError) as exc_info:
                _consume_cost(0.02)
            # inner limit should be the one that triggered
            assert exc_info.value.source is inner
            assert exc_info.value.limit == 0.01

    # outer tracked the full cost
    assert outer.usage == 0.025


def test_stacking_cost_limits_outer_exceeded() -> None:
    outer = cost_limit(0.01)
    inner = cost_limit(0.05)

    with outer:
        with inner:
            with pytest.raises(LimitExceededError) as exc_info:
                _consume_cost(0.02)
            # outer limit should be the one that triggered (checked root to leaf)
            assert exc_info.value.source is outer
            assert exc_info.value.limit == 0.01


def _counting_model(calls: list[list[ChatMessage]]) -> Model:
    """A model which records each provider call."""

    def outputs(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append(input)
        return ModelOutput.from_content("mockllm/model", "hello")

    return get_model("mockllm/model", custom_outputs=outputs)


async def test_generate_refused_when_cost_limit_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with cost_limit(0.01) as limit:
        record_model_cost(0.01)
        with pytest.raises(LimitExceededError) as exc_info:
            await model.generate("")

    assert calls == []
    assert exc_info.value.type == "cost"
    assert exc_info.value.value == 0.01
    assert exc_info.value.limit == 0.01
    assert exc_info.value.source is limit
    assert exc_info.value.message.startswith("Cost limit reached.")


async def test_generate_dispatched_when_cost_limit_not_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with priced_models({"model": 1.0}), cost_limit(0.01):
        record_model_cost(0.005)
        await model.generate("")

    assert len(calls) == 1


async def test_generate_refused_when_outer_cost_limit_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with cost_limit(0.01) as outer:
        record_model_cost(0.01)
        with cost_limit(1.0):
            with pytest.raises(LimitExceededError) as exc_info:
                await model.generate("")

    assert calls == []
    assert exc_info.value.source is outer


async def test_generate_retry_refused_when_cost_limit_reached_in_on_stream() -> None:
    calls: list[list[ChatMessage]] = []

    with priced_models({"model": 1.0}), cost_limit(1.0) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            await generate_with_retry_boundary(calls, lambda: record_model_cost(1.0))

    # only the failed first attempt reached the provider
    assert len(calls) == 1
    assert exc_info.value.source is limit


@pytest.fixture
def ten_dollar_calls() -> Generator[None, None, None]:
    """Price mockllm/model so that each `_priced_model` call costs $10."""
    clear_model_info_cache()
    set_model_info(
        "model",
        ModelInfo(
            cost=ModelCost(
                input=5_000_000.0,
                output=5_000_000.0,
                input_cache_write=0.0,
                input_cache_read=0.0,
            )
        ),
    )
    yield
    clear_model_info_cache()


def _priced_model(calls: list[list[ChatMessage]]) -> Model:
    """A model whose calls each use 2 tokens (1 in, 1 out) and record the call."""

    def outputs(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append(input)
        output = ModelOutput.from_content("mockllm/model", "hello")
        output.usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
        return output

    return get_model("mockllm/model", custom_outputs=outputs)


@pytest.mark.usefixtures("ten_dollar_calls")
async def test_cost_charged_when_child_token_limit_raises() -> None:
    calls: list[list[ChatMessage]] = []
    model = _priced_model(calls)

    @agent
    def one_call() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            await model.generate(state.messages)
            return state

        return execute

    with cost_limit(15.0) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            for _ in range(3):
                _, child_error = await run(one_call(), "hi", limits=[token_limit(1)])
                assert child_error is not None and child_error.type == "token"

    # the second call crossed the cost limit and its child token limit
    # together: their combined error, cost first, is not run()'s to catch
    assert len(calls) == 2
    assert limit.usage == pytest.approx(20.0)
    assert exc_info.value.type == "cost"
    assert exc_info.value.source is limit
    assert [error.type for error in exc_info.value.limits] == ["cost", "token"]


@pytest.mark.usefixtures("ten_dollar_calls")
async def test_token_limit_raise_charges_cost_once() -> None:
    calls: list[list[ChatMessage]] = []
    model = _priced_model(calls)

    with cost_limit(100.0) as limit:
        with token_limit(1):
            with pytest.raises(LimitExceededError) as exc_info:
                await model.generate("")

    assert exc_info.value.type == "token"
    assert len(calls) == 1
    assert limit.usage == pytest.approx(10.0)


def test_suspend_cost_limit_skips_recording_and_check() -> None:
    with cost_limit(0.01) as limit:
        with suspend_cost_limit():
            _consume_cost(1.0)
        assert limit.usage == 0


def test_suspend_cost_limit_skips_check_of_cost_already_recorded() -> None:
    with cost_limit(0.01):
        record_model_cost(1.0)
        with suspend_cost_limit():
            check_cost_limit()
        with pytest.raises(LimitExceededError):
            check_cost_limit()


def test_suspend_cost_limit_resumes_metering_on_exit() -> None:
    with cost_limit(0.01) as limit:
        with suspend_cost_limit():
            _consume_cost(1.0)

        with pytest.raises(LimitExceededError):
            _consume_cost(0.02)

        assert limit.usage == 0.02


def test_suspend_limits_skips_cost_token_and_turn_metering() -> None:
    with cost_limit(0.01) as cost, token_limit(10) as tokens, turn_limit(1) as turns:
        with suspend_limits():
            _consume_cost(1.0)
            record_model_usage(
                ModelUsage(input_tokens=100, output_tokens=100, total_tokens=200)
            )
            record_turn()
            record_turn()
        assert cost.usage == 0
        assert tokens.usage == 0
        assert turns.usage == 0


def test_suspend_cost_limit_with_no_active_limit() -> None:
    with suspend_cost_limit():
        _consume_cost(1.0)


def test_suspend_cost_limit_hides_inner_cost_limit() -> None:
    with cost_limit(0.01) as outer:
        with suspend_cost_limit():
            with cost_limit(0.005) as inner:
                _consume_cost(1.0)
            assert inner.usage == 0
        assert outer.usage == 0


def test_suspend_cost_limit_exception_restores_state() -> None:
    with cost_limit(0.01) as limit:
        with pytest.raises(RuntimeError):
            with suspend_cost_limit():
                _consume_cost(1.0)
                raise RuntimeError("boom")

        with pytest.raises(LimitExceededError):
            _consume_cost(0.02)

        assert limit.usage == 0.02


async def test_suspend_cost_limit_is_per_task() -> None:
    """Suspension in one async task must not bleed into a sibling task."""
    suspended = anyio.Event()
    metered = anyio.Event()
    with cost_limit(0.01) as limit:

        async def suspended_task() -> None:
            with suspend_cost_limit():
                _consume_cost(1.0)
                suspended.set()
                await metered.wait()

        async def metered_task() -> None:
            await suspended.wait()
            try:
                with pytest.raises(LimitExceededError):
                    _consume_cost(0.02)
            finally:
                metered.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(suspended_task)
            tg.start_soon(metered_task)

        assert limit.usage == 0.02


@pytest.mark.usefixtures("ten_dollar_calls")
async def test_suspend_cost_limit_lets_a_model_call_exceed_the_limit() -> None:
    calls: list[list[ChatMessage]] = []
    model = _priced_model(calls)

    with cost_limit(5.0) as limit:
        with suspend_cost_limit():
            output = await model.generate("")
        assert limit.usage == 0

    assert len(calls) == 1
    assert output.usage is not None
    assert output.usage.total_cost == pytest.approx(10.0)


async def test_suspend_cost_limit_dispatches_when_limit_already_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with cost_limit(0.01):
        record_model_cost(0.01)
        with suspend_cost_limit():
            await model.generate("")

    assert len(calls) == 1


def test_under_cost_limit() -> None:
    assert not under_cost_limit()
    # a meter with no budget is not a cost limit
    with cost_limit(None):
        assert not under_cost_limit()
        with cost_limit(1.0):
            assert under_cost_limit()
            with cost_limit(None):
                assert under_cost_limit()
            with suspend_cost_limit():
                assert not under_cost_limit()
    # any budget is a cost limit, zero included, also behind a meter
    with cost_limit(0.0):
        assert under_cost_limit()
        with cost_limit(None):
            assert under_cost_limit()


@pytest.mark.parametrize(
    "usage,reported",
    [
        (None, False),
        (ModelUsage(), False),
        (ModelUsage(input_tokens_cache_read=0, input_tokens_cache_write=0), False),
        # reasoning tokens are part of output and total_cost is computed by
        # Inspect, so neither makes usage reported
        (ModelUsage(reasoning_tokens=5, total_cost=1.0), False),
        (ModelUsage(input_tokens=1), True),
        (ModelUsage(output_tokens=1), True),
        (ModelUsage(total_tokens=1), True),
        (ModelUsage(input_tokens_cache_read=1), True),
        (ModelUsage(input_tokens_cache_write=1), True),
    ],
)
def test_usage_reported(usage: ModelUsage | None, reported: bool) -> None:
    assert usage_reported(usage) is reported


_UNREPORTED_USAGE_MESSAGE = (
    "cost_limit requires usage for every model call made under it. The provider "
    "returned a response from 'mockllm/model' without usage, so its cost is "
    "unknown. If the model streams its responses, its provider may not report "
    "usage for streams; turn streaming off with -M streaming=false (-M "
    "stream=false for OpenAI-compatible providers and SageMaker) where the "
    "provider accepts it, or see the cost limit documentation for providers that "
    "do not."
)


def test_check_usage_reported() -> None:
    model = get_model("mockllm/model")
    unreported = ModelUsage()

    # not under a cost limit: nothing is required
    check_usage_reported(model, None)
    with cost_limit(None):
        check_usage_reported(model, unreported)
    with cost_limit(1.0), suspend_cost_limit():
        check_usage_reported(model, None)

    with cost_limit(1.0) as limit:
        check_usage_reported(model, ModelUsage(input_tokens=1))
        # a rejection is exempt
        check_usage_reported(model, None, rejection=True)
        for usage in (None, unreported):
            with pytest.raises(UnmeteredCallError) as exc_info:
                check_usage_reported(model, usage)
            assert str(exc_info.value) == _UNREPORTED_USAGE_MESSAGE
            # nothing is charged or marked
            assert limit.usage == 0
            assert limit.limit == 1.0
            check_cost_limit()
        # a reported call afterwards passes
        check_usage_reported(model, ModelUsage(output_tokens=1))


_UNKNOWN_MODEL_MESSAGE = (
    "cost_limit requires cost data for every model called under it. No cost data "
    "for 'mockllm/model'. It is not in the model database, so use set_model_info() "
    "with a ModelInfo that includes cost to configure pricing."
)
_KNOWN_MODEL_MESSAGE = (
    "cost_limit requires cost data for every model called under it. No cost data "
    "for 'mockllm/model'. Use set_model_cost() or --model-cost-config to configure "
    "pricing."
)


@pytest.mark.parametrize("known", [False, True], ids=("unknown", "known"))
async def test_unpriced_model_refused_before_dispatch_under_cost_limit(
    known: bool,
) -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)
    transcript = Transcript()
    init_transcript(transcript)
    clear_model_info_cache()
    if known:
        # in the model database, without cost data
        set_model_info("model", ModelInfo())
    try:
        with (
            cost_limit(1.0) as cost,
            token_limit(None) as tokens,
            turn_limit(None) as turns,
        ):
            with pytest.raises(UnmeteredCallError) as exc_info:
                await model.generate("")
    finally:
        clear_model_info_cache()

    assert calls == []
    assert exc_info.value.message == (
        _KNOWN_MODEL_MESSAGE if known else _UNKNOWN_MODEL_MESSAGE
    )
    # nothing is recorded or counted for the refused call
    assert not any(
        isinstance(e, ModelEvent | SampleLimitEvent) for e in transcript.events
    )
    assert (cost.usage, tokens.usage, turns.usage) == (0, 0, 0)


async def test_unpriced_model_refused_with_token_limits_suspended() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with cost_limit(1.0), suspend_token_limit():
        with pytest.raises(UnmeteredCallError):
            await model.generate("")

    assert calls == []


async def test_unpriced_native_compaction_refused_under_cost_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compactions = 0

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage | None]:
        nonlocal compactions
        compactions += 1
        return [ChatMessageUser(content="compacted")], None

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    model = get_model("mockllm/model")

    with cost_limit(1.0):
        with pytest.raises(UnmeteredCallError):
            await model.compact([ChatMessageUser(content="hi")], [])

    assert compactions == 0


async def test_unpriced_retry_refused_when_a_budget_is_set_at_the_retry_boundary() -> (
    None
):
    calls: list[list[ChatMessage]] = []
    meter = cost_limit(None)

    def set_budget() -> None:
        meter.limit = 1.0

    with meter:
        with pytest.raises(UnmeteredCallError):
            await generate_with_retry_boundary(calls, set_budget)

    # only the failed first attempt, sent under the meter, reached the provider
    assert len(calls) == 1


async def test_unpriced_compaction_retry_refused_when_a_budget_is_set_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meter = cost_limit(None)
    compactions = 0

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage | None]:
        nonlocal compactions
        compactions += 1
        # a budget is set while the first attempt runs, which then fails
        meter.limit = 1.0
        raise RuntimeError("retry me")

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    model = get_model("mockllm/model", config=GenerateConfig(max_retries=1))
    monkeypatch.setattr(
        model.api, "should_retry", lambda ex: isinstance(ex, RuntimeError)
    )

    with meter:
        with pytest.raises(UnmeteredCallError):
            await model.compact([ChatMessageUser(content="hi")], [])

    assert compactions == 1


async def test_zero_priced_model_dispatched_under_cost_limit() -> None:
    calls: list[list[ChatMessage]] = []
    model = _priced_model(calls)

    # cost data of zero is cost data
    with priced_models({"model": 0.0}), cost_limit(1.0) as limit:
        output = await model.generate("")

    assert len(calls) == 1
    assert output.usage is not None and output.usage.total_cost == 0
    assert limit.usage == 0


async def test_unpriced_model_called_with_cost_suspended() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    # as an approver's, reviewer's or monitor's call runs
    with cost_limit(1.0):
        with suspend_cost_limit():
            await model.generate("")

    assert len(calls) == 1


@pytest.mark.parametrize("limit", [None, "meter"])
async def test_unpriced_model_called_without_cost_limit(limit: str | None) -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with cost_limit(None) if limit == "meter" else contextlib.nullcontext():
        await model.generate("")

    assert len(calls) == 1


@pytest.mark.usefixtures("ten_dollar_calls")
async def test_priced_call_runs_and_is_charged_after_an_unpriced_refusal() -> None:
    calls: list[list[ChatMessage]] = []
    priced = _priced_model(calls)
    unpriced = get_model(
        "mockllm/unpriced",
        custom_outputs=lambda *args: ModelOutput.from_content("mockllm/unpriced", "hi"),
    )

    with cost_limit(100.0) as limit:
        with pytest.raises(UnmeteredCallError):
            await unpriced.generate("")
        # nothing is marked: the limit still admits priced calls
        await priced.generate("")
        # and refuses the unpriced model again
        with pytest.raises(UnmeteredCallError):
            await unpriced.generate("")

    assert len(calls) == 1
    assert limit.usage == pytest.approx(10.0)


async def test_unpriced_cache_hit_served_under_cost_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    await model.generate("cached", cache=True)
    with cost_limit(1.0):
        # a cache hit sends nothing, so it is served
        output = await model.generate("cached", cache=True)
        assert output.completion == "hello"
        # a cache miss would be sent, so it is refused
        with pytest.raises(UnmeteredCallError):
            await model.generate("not cached", cache=True)

    assert len(calls) == 1


async def test_unpriced_refusal_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)
    asked: list[BaseException] = []

    def should_retry(ex: BaseException) -> bool:
        asked.append(ex)
        return True

    # a provider that would retry any error
    monkeypatch.setattr(model.api, "should_retry", should_retry)

    with cost_limit(1.0):
        with pytest.raises(UnmeteredCallError):
            await model.generate("", config=GenerateConfig(max_retries=2))

    assert asked == []
    assert calls == []


def _unreported_model(
    calls: list[list[ChatMessage]],
    rejection: bool = False,
    usage: ModelUsage | None = ModelUsage(),
) -> Model:
    """A model whose replies report `usage` (zero by default), and record each call."""

    def outputs(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append(input)
        output = ModelOutput.from_content(
            "mockllm/model",
            "too long" if rejection else "hello",
            stop_reason="model_length" if rejection else "stop",
        )
        output.usage = usage
        output._rejection = rejection
        return output

    return get_model("mockllm/model", custom_outputs=outputs)


@pytest.mark.parametrize("usage", [None, ModelUsage()], ids=["none", "zeros"])
async def test_reply_without_usage_fails_under_cost_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, usage: ModelUsage | None
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))
    if usage is None:
        # mockllm fills in usage a reply lacks
        monkeypatch.setattr(mockllm.MockLLM, "_ensure_default_usage", _keep_usage)
    calls: list[list[ChatMessage]] = []
    model = _unreported_model(calls, usage=usage)
    # a provider that would retry any error
    monkeypatch.setattr(model.api, "should_retry", lambda ex: True)
    transcript = Transcript()
    init_transcript(transcript)

    with (
        priced_models({"model": 1.0}),
        cost_limit(1.0) as cost,
        token_limit(1_000) as tokens,
        turn_limit(10) as turns,
    ):
        for _ in range(2):
            with pytest.raises(UnmeteredCallError) as exc_info:
                await model.generate(
                    "", cache=True, config=GenerateConfig(max_retries=2)
                )
            assert str(exc_info.value) == _UNREPORTED_USAGE_MESSAGE

    # each call was sent once, and neither was retried, cached or marked:
    # the second call was sent and failed in the same way
    assert len(calls) == 2
    assert (cost.usage, tokens.usage, turns.usage) == (0, 0, 0)
    events = [e for e in transcript.events if isinstance(e, ModelEvent)]
    assert len(events) == 2
    for event in events:
        # the attempt's event records the error and the provider's call
        assert event.error == _UNREPORTED_USAGE_MESSAGE
        assert event.call is not None
        assert event.call.response == {"content": "hello"}
        assert event.pending is None


async def _keep_usage(*args: Any) -> None:
    pass


async def test_streamed_reply_without_usage_drops_its_partial_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list[str] = []
    generate = mockllm.MockLLM.generate

    async def streamed(self: mockllm.MockLLM, **kwargs: Any) -> Any:
        await report_model_stream_delta(StreamTextEvent(text="hel"))
        event = _active_model_event.get()
        assert isinstance(event, ModelEvent)
        published.append(event.output.completion)
        return await generate(self, **kwargs)

    async def on_stream(event: StreamEvent) -> None:
        pass

    monkeypatch.setattr(mockllm.MockLLM, "generate", streamed)
    model = _unreported_model([])
    transcript = Transcript()
    init_transcript(transcript)

    with priced_models({"model": 1.0}), cost_limit(1.0):
        with pytest.raises(UnmeteredCallError):
            await model.generate("", on_stream=on_stream)

    # the partial output was published, then dropped with the failed reply
    assert published == ["hel"]
    [event] = [e for e in transcript.events if isinstance(e, ModelEvent)]
    assert event.output.completion == ""
    assert event.pending is None
    assert event.error == _UNREPORTED_USAGE_MESSAGE
    assert event.call is not None


async def test_rejection_without_usage_returned_under_cost_limit() -> None:
    calls: list[list[ChatMessage]] = []
    model = _unreported_model(calls, rejection=True)

    with priced_models({"model": 1.0}), cost_limit(1.0) as limit:
        output = await model.generate("")

    assert output.stop_reason == "model_length"
    assert limit.usage == 0


@pytest.mark.parametrize("scope", ["none", "meter", "suspended"])
async def test_reply_without_usage_returned_outside_cost_limit(scope: str) -> None:
    calls: list[list[ChatMessage]] = []
    model = _unreported_model(calls)

    with priced_models({"model": 1.0}):
        if scope == "none":
            output = await model.generate("")
        elif scope == "meter":
            with cost_limit(None):
                output = await model.generate("")
        else:
            with cost_limit(1.0), suspend_cost_limit():
                output = await model.generate("")

    assert output.completion == "hello"


def test_reply_without_usage_fails_the_sample_under_a_cost_limit() -> None:
    calls: list[list[ChatMessage]] = []
    model = _unreported_model(calls)

    with priced_models({"model": 1.0}):
        [log] = eval(
            Task(dataset=[Sample(input="hi")], cost_limit=1.0),
            model=model,
            display="none",
        )

    assert log.samples is not None
    [sample] = log.samples
    assert sample.error is not None
    assert sample.error.message == _UNREPORTED_USAGE_MESSAGE
    assert sample.output.empty


@pytest.mark.parametrize("usage", [None, ModelUsage()], ids=["none", "zeros"])
async def test_native_compaction_without_usage_fails_under_cost_limit(
    monkeypatch: pytest.MonkeyPatch, usage: ModelUsage | None
) -> None:
    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage | None]:
        return [ChatMessageUser(content="compacted")], usage

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    model = get_model("mockllm/model")
    messages: list[ChatMessage] = [ChatMessageUser(content="hi")]

    with priced_models({"model": 1.0}):
        with cost_limit(1.0) as limit:
            with pytest.raises(UnmeteredCallError) as exc_info:
                await model.compact(messages, [])
        assert str(exc_info.value) == _UNREPORTED_USAGE_MESSAGE
        assert limit.usage == 0

        # outside a cost limit, or with cost suspended, it is returned
        compacted, _ = await model.compact(messages, [])
        assert compacted[0].text == "compacted"
        with cost_limit(1.0), suspend_cost_limit():
            await model.compact(messages, [])


async def test_native_compaction_without_usage_logs_its_request_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The compaction request is logged as failed with the error, as generate's is."""

    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage | None]:
        return [ChatMessageUser(content="compacted")], None

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    model = get_model("mockllm/model")
    log = Transcript()
    init_transcript(log)

    with priced_models({"model": 1.0}), cost_limit(1.0):
        with pytest.raises(UnmeteredCallError):
            await model.compact([ChatMessageUser(content="hi")], [])

    (event,) = [e for e in log.events if isinstance(e, ModelEvent)]
    assert event.origin == "compaction"
    assert event.pending is None
    assert event.error == _UNREPORTED_USAGE_MESSAGE
    assert event.output.empty


async def test_native_compaction_with_usage_charged_under_cost_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage | None]:
        return [ChatMessageUser(content="compacted")], ModelUsage(
            input_tokens=1, output_tokens=1, total_tokens=2
        )

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    model = get_model("mockllm/model")

    with priced_models({"model": 1_000_000.0}), cost_limit(10.0) as limit:
        await model.compact([ChatMessageUser(content="hi")], [])

    assert limit.usage == pytest.approx(2.0)


def _live(key: str) -> list[pytest.MarkDecorator]:
    return [
        pytest.mark.api,
        pytest.mark.skipif(os.environ.get(key) is None, reason=f"needs {key}"),
    ]


@pytest.mark.parametrize("streamed", [False, True], ids=["unstreamed", "streamed"])
@pytest.mark.parametrize(
    "model",
    [
        pytest.param("anthropic/claude-haiku-4-5", marks=_live("ANTHROPIC_API_KEY")),
        pytest.param("google/gemini-3.1-flash-lite", marks=_live("GOOGLE_API_KEY")),
        # chat completions, then responses
        pytest.param("openai/gpt-4o-mini", marks=_live("OPENAI_API_KEY")),
        pytest.param("openai/gpt-6-luna", marks=_live("OPENAI_API_KEY")),
    ],
)
async def test_live_reply_is_charged_under_cost_limit(
    model: str, streamed: bool
) -> None:
    streams: list[StreamEvent] = []

    async def on_stream(event: StreamEvent) -> None:
        streams.append(event)

    # Anthropic streams by default above 8192 max_tokens, so pin its mode
    anthropic = model.startswith("anthropic/")
    model_args: dict[str, Any] = {"streaming": streamed} if anthropic else {}
    config = GenerateConfig(max_tokens=1024) if anthropic else GenerateConfig()

    with priced_models({model: 1.0}), cost_limit(1.0) as limit:
        output = await get_model(model, **model_args).generate(
            "Reply with one short sentence about the sea.",
            config=config,
            on_stream=on_stream if streamed else None,
        )

    assert output.completion
    assert bool(streams) == streamed
    assert limit.usage > 0


def _consume_cost(amount: float) -> None:
    record_model_cost(amount)
    check_cost_limit()
