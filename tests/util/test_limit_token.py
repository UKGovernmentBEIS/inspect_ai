from pathlib import Path
from typing import Any, Generator

import anyio
import pytest
from test_helpers.limits import generate_with_retry_boundary

from inspect_ai import eval
from inspect_ai._eval.task.task import Task
from inspect_ai._util._async import tg_collect
from inspect_ai.event._model import ModelEvent
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model import ChatMessage, ChatMessageUser, GenerateConfig
from inspect_ai.model._model import Model, get_model
from inspect_ai.model._model_output import ModelOutput, ModelUsage
from inspect_ai.model._providers import mockllm
from inspect_ai.solver._fork import fork
from inspect_ai.solver._solver import Generate, solver
from inspect_ai.solver._task_state import TaskState
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.util._limit import (
    LimitExceededError,
    TokenLimit,
    _CostLimit,
    check_token_limit,
    cost_limit,
    message_limit,
    parse_token_limit,
    record_model_cost,
    record_model_usage,
    record_turn,
    resolve_token_limit,
    suspend_limits,
    suspend_token_limit,
    token_limit,
    token_limit_fields,
    token_limit_usage,
    turn_limit,
)


@pytest.fixture
def model() -> Model:
    """A model which uses one token per generate call."""

    def repeat_forever(output: ModelOutput) -> Generator[ModelOutput, None, None]:
        while True:
            yield output

    output = ModelOutput.from_content("mockllm/model", "hello")
    output.usage = ModelUsage(total_tokens=1)
    return get_model("mockllm/model", custom_outputs=repeat_forever(output))


def test_can_record_model_usage_with_no_active_limits() -> None:
    record_model_usage(ModelUsage(total_tokens=1))


def test_can_check_token_limit_with_no_active_limits() -> None:
    check_token_limit()


def test_validates_limit_parameter() -> None:
    with pytest.raises(ValueError):
        token_limit(-1)


def test_can_create_with_none_limit() -> None:
    with token_limit(None):
        _consume_tokens(10)


def test_can_create_with_zero_limit() -> None:
    with token_limit(0):
        pass


def test_does_not_raise_error_when_limit_not_exceeded() -> None:
    _consume_tokens(10)

    with token_limit(10):
        _consume_tokens(10)


def test_raises_error_when_limit_exceeded() -> None:
    with token_limit(10) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            _consume_tokens(11)

    assert exc_info.value.type == "token"
    assert exc_info.value.value == 11
    assert exc_info.value.limit == 10
    assert exc_info.value.source is limit


def test_raises_error_when_limit_repeatedly_exceeded() -> None:
    with token_limit(10):
        with pytest.raises(LimitExceededError):
            _consume_tokens(11)
        with pytest.raises(LimitExceededError) as exc_info:
            _consume_tokens(1)

    assert exc_info.value.type == "token"
    assert exc_info.value.value == 12
    assert exc_info.value.limit == 10


def test_raises_error_when_limit_exceeded_incrementally() -> None:
    with token_limit(10):
        _consume_tokens(5)
        with pytest.raises(LimitExceededError):
            _consume_tokens(6)


def test_stack_can_trigger_outer_limit() -> None:
    _consume_tokens(5)

    with token_limit(10):
        _consume_tokens(6)

        with token_limit(11):
            with pytest.raises(LimitExceededError) as exc_info:
                # Should trigger outer limit (10).
                _consume_tokens(5)

    assert exc_info.value.limit == 10


def test_stack_can_trigger_inner_limit() -> None:
    _consume_tokens(5)

    with token_limit(10):
        _consume_tokens(1)

        with token_limit(5):
            with pytest.raises(LimitExceededError) as exc_info:
                # Should trigger inner limit (5).
                _consume_tokens(6)

    assert exc_info.value.limit == 5


def test_out_of_scope_limits_are_not_checked() -> None:
    with token_limit(10):
        _consume_tokens(5)

    _consume_tokens(100)


def test_outer_limit_is_checked_after_inner_limit_popped() -> None:
    _consume_tokens(5)

    with token_limit(10):
        _consume_tokens(5)

        with token_limit(5):
            _consume_tokens(1)

        with pytest.raises(LimitExceededError) as exc_info:
            # Should trigger outer limit (10).
            _consume_tokens(5)

    assert exc_info.value.limit == 10
    assert exc_info.value.value == 11


def test_outermost_limit_raises_error_when_multiple_limits_exceeded() -> None:
    with pytest.raises(LimitExceededError) as exc_info:
        with token_limit(1) as outer:
            with token_limit(2):
                _consume_tokens(10)

    # The outermost limit is the one that the error is raised against, despite both
    # limits being exceeded.
    # This prevents sub-agent architectures (e.g. one that dispatches a new sub-agent
    # each time a sub-agent reaches a token limit) from getting stuck in an infinite
    # loop.
    assert exc_info.value.limit == 1
    assert exc_info.value.source is outer


def test_can_get_limit_value() -> None:
    limit = token_limit(10)

    assert limit.limit == 10


def test_can_update_limit_value() -> None:
    limit = token_limit(10)

    with limit:
        _consume_tokens(5)

        limit.limit = 20
        _consume_tokens(15)

        limit.limit = 10

        with pytest.raises(LimitExceededError) as exc_info:
            check_token_limit()
            assert exc_info.value.value == 20

        limit.limit = None
        _consume_tokens(5)

    assert limit.limit is None


def test_can_get_usage_while_context_manager_open() -> None:
    with token_limit(10) as limit:
        _consume_tokens(5)

        assert limit.usage == 5


def test_can_get_usage_before_context_manager_opened() -> None:
    limit = token_limit(10)

    assert limit.usage == 0


def test_can_get_usage_after_context_manager_closed() -> None:
    with token_limit(10) as limit:
        _consume_tokens(5)

    assert limit.usage == 5


def test_can_get_usage_nested() -> None:
    with token_limit(10) as limit_outer:
        _consume_tokens(5)
        with token_limit(10) as limit_inner:
            _consume_tokens(5)

    assert limit_outer.usage == 10
    assert limit_inner.usage == 5


def test_can_get_usage_after_limit_error() -> None:
    with pytest.raises(LimitExceededError):
        with token_limit(10) as limit:
            _consume_tokens(15)

    assert limit.usage == 15


def test_token_limit_usage_none_when_no_active_limit() -> None:
    assert token_limit_usage() is None


def test_token_limit_usage_none_when_no_ceiling() -> None:
    # an unlimited scope reports no usage: the value is only meaningful
    # against a configured ceiling
    with token_limit(None):
        _consume_tokens(5)
        assert token_limit_usage() is None


def test_token_limit_usage_reports_all_metered_value() -> None:
    with token_limit(1000):
        _consume_tokens(42)
        assert token_limit_usage() == 42


def test_token_limit_usage_reports_output_metered_value() -> None:
    with token_limit(1000, type="output"):
        _consume_usage(input_tokens=100, output_tokens=7)
        # an "output" limit meters output tokens only
        assert token_limit_usage() == 7


def test_token_limit_usage_reports_formula_metered_value() -> None:
    with token_limit(1000, type="input * 0.5 + output"):
        _consume_usage(input_tokens=10, output_tokens=2)
        # floor(10 * 0.5 + 2) == 7
        assert token_limit_usage() == 7


def test_token_limit_usage_reports_root_when_nested() -> None:
    # usage reflects the outermost (sample-level) limit, not the inner scope
    with token_limit(1000):
        _consume_tokens(5)
        with token_limit(1000):
            _consume_tokens(3)
            assert token_limit_usage() == 8


async def test_can_get_remaining() -> None:
    limit = token_limit(10)
    with limit:
        _consume_tokens(4)

        assert limit.remaining is not None
        assert limit.remaining == 6


def test_cannot_reuse_context_manager() -> None:
    limit = token_limit(10)
    with limit:
        pass

    with pytest.raises(RuntimeError) as exc_info:
        # Reusing the same Limit instance.
        with limit:
            pass

    assert "Each Limit may only be used once in a single 'with' block" in str(
        exc_info.value
    )


def test_cannot_reuse_context_manager_in_stack() -> None:
    limit = token_limit(10)

    with pytest.raises(RuntimeError) as exc_info:
        with limit:
            # Reusing the same Limit instance in a stack.
            with limit:
                pass

    assert "Each Limit may only be used once in a single 'with' block" in str(
        exc_info.value
    )


async def test_same_context_manager_across_async_contexts():
    async def async_task():
        _consume_tokens(5)

        with token_limit(10):
            # Incrementally use 10 tokens (should not exceed the limit).
            for _ in range(10):
                _consume_tokens(1)
                # Yield to the event loop to allow other coroutines to run.
                await anyio.sleep(0)
            with pytest.raises(LimitExceededError) as exc_info:
                _consume_tokens(1)
                assert exc_info.value.value == 11

    # This will result in 3 distinct "trees" each with 1 root node.
    await tg_collect([async_task for _ in range(3)])


def test_parallel_nested_forks(model: Model):
    """An eval which has 2 levels of forking."""

    @solver
    def forking_solver():
        async def solve(state: TaskState, generate: Generate):
            """Consumes 13 tokens: 1 itself, 12 for the forks."""
            with token_limit(13):
                await model.generate("")

                # Consumes 12 tokens.
                await fork(state, [outer_fork() for _ in range(3)])

                with pytest.raises(LimitExceededError) as exc_info:
                    # The limit has been reached, so this call is not sent.
                    await model.generate("")
                    assert exc_info.value.value == 13

            return state

        return solve

    @solver
    def outer_fork():
        async def solve(state: TaskState, generate: Generate):
            """Consumes 4 tokens: 1 itself and 3 for the inner forks."""
            with token_limit(4):
                await model.generate("")

                # Consumes 3 tokens.
                await fork(state, [inner_fork() for _ in range(3)])

                with pytest.raises(LimitExceededError) as exc_info:
                    # The limit has been reached, so this call is not sent.
                    await model.generate("")
                    assert exc_info.value.value == 4

            return state

        return solve

    @solver
    def inner_fork():
        async def solve(state: TaskState, generate: Generate):
            """Consumes 1 token."""
            with token_limit(1):
                await model.generate("")

                with pytest.raises(LimitExceededError) as exc_info:
                    # The limit has been reached, so this call is not sent.
                    await model.generate("")
                    assert exc_info.value.value == 1

            return state

        return solve

    result = eval(Task(solver=forking_solver()))[0]

    assert result.status == "success"
    assert result.stats.model_usage["mockllm/model"].total_tokens == 13


def test_suspend_token_limit_skips_recording_and_check() -> None:
    with token_limit(10) as limit:
        with suspend_token_limit():
            _consume_tokens(100)
        assert limit.usage == 0


def test_suspend_token_limit_skips_check_with_explicit_check() -> None:
    with token_limit(10):
        with suspend_token_limit():
            record_model_usage(ModelUsage(total_tokens=100))
            check_token_limit()


def test_suspend_token_limit_resumes_metering_on_exit() -> None:
    with token_limit(10) as limit:
        with suspend_token_limit():
            _consume_tokens(100)

        assert limit.usage == 0

        with pytest.raises(LimitExceededError):
            _consume_tokens(11)


def test_suspend_token_limit_with_no_active_limit() -> None:
    with suspend_token_limit():
        _consume_tokens(100)


def test_suspend_token_limit_nested() -> None:
    with token_limit(10) as limit:
        with suspend_token_limit():
            _consume_tokens(50)
            with suspend_token_limit():
                _consume_tokens(50)
            _consume_tokens(50)
        assert limit.usage == 0


def test_suspend_token_limit_hides_inner_token_limit() -> None:
    with token_limit(10) as outer:
        with suspend_token_limit():
            with token_limit(5) as inner:
                _consume_tokens(100)
            assert inner.usage == 0
        assert outer.usage == 0


def test_suspend_token_limit_exception_restores_state() -> None:
    with token_limit(10) as limit:
        with pytest.raises(RuntimeError):
            with suspend_token_limit():
                _consume_tokens(100)
                raise RuntimeError("boom")

        # Metering should be resumed after the suspension exits.
        with pytest.raises(LimitExceededError):
            _consume_tokens(11)

        assert limit.usage == 11


async def test_suspend_token_limit_is_per_task() -> None:
    """Suspension in one async task must not bleed into a sibling task."""

    async def suspended_task() -> int:
        with suspend_token_limit():
            _consume_tokens(100)
            await anyio.sleep(0)
        return 1

    async def metered_task() -> int:
        # Sibling task is not suspended; recording must apply to its own limit.
        with token_limit(10) as limit:
            await anyio.sleep(0)
            _consume_tokens(5)
            assert limit.usage == 5
        return 2

    with token_limit(1000) as outer:
        await tg_collect([suspended_task, metered_task])

    # Only the metered_task's 5 tokens propagate to the outer limit;
    # the suspended_task's 100 are dropped.
    assert outer.usage == 5


def test_output_type_meters_only_output_tokens() -> None:
    with token_limit(10, type="output"):
        # input tokens do not count against an output-type limit
        _consume_usage(input_tokens=100, output_tokens=5)

        with pytest.raises(LimitExceededError) as exc_info:
            _consume_usage(input_tokens=0, output_tokens=6)

    assert exc_info.value.type == "token"
    assert exc_info.value.value == 11
    assert exc_info.value.limit == 10
    assert exc_info.value.message.startswith("Output token limit exceeded")


def test_output_type_usage_and_remaining() -> None:
    with token_limit(10, type="output") as limit:
        _consume_usage(input_tokens=100, output_tokens=4)

        assert limit.usage == 4
        assert limit.remaining == 6


def test_mixed_type_stacking() -> None:
    with token_limit(100) as outer:
        with token_limit(10, type="output") as inner:
            # 55 total tokens, 5 output tokens
            _consume_usage(input_tokens=50, output_tokens=5)

            assert outer.usage == 55
            assert inner.usage == 5

            with pytest.raises(LimitExceededError) as exc_info:
                # inner output limit (10) trips before outer total limit (100)
                _consume_usage(input_tokens=0, output_tokens=6)

    assert exc_info.value.source is inner


def test_mixed_type_stacking_outer_output_limit() -> None:
    with token_limit(10, type="output") as outer:
        with token_limit(100) as inner:
            with pytest.raises(LimitExceededError) as exc_info:
                # 111 total tokens exceeds inner (100); 11 output tokens exceeds
                # outer (10); the outermost limit raises.
                _consume_usage(input_tokens=100, output_tokens=11)

    assert exc_info.value.source is outer
    assert inner.usage == 111


def test_token_limit_accepts_token_limit_spec() -> None:
    with token_limit(TokenLimit(tokens=10, type="output")) as limit:
        assert limit.limit == 10
        assert limit.type == "output"

        with pytest.raises(LimitExceededError):
            _consume_usage(input_tokens=0, output_tokens=11)


def test_token_limit_rejects_spec_and_type() -> None:
    with pytest.raises(ValueError):
        token_limit(TokenLimit(tokens=10, type="output"), type="output")


def test_token_limit_rejects_invalid_type() -> None:
    with pytest.raises(ValueError):
        token_limit(10, type="outputs")


def test_formula_meters_input_and_output() -> None:
    with token_limit(10, type="input + output") as limit:
        _consume_usage(input_tokens=4, output_tokens=3)

        assert limit.usage == 7

        with pytest.raises(LimitExceededError) as exc_info:
            _consume_usage(input_tokens=0, output_tokens=4)

    assert exc_info.value.type == "token"
    assert exc_info.value.value == 11
    assert "input + output" in exc_info.value.message


def test_formula_floors_result() -> None:
    with token_limit(100, type="input * 0.1") as limit:
        # 25 * 0.1 = 2.5 -> floored to 2
        _consume_usage(input_tokens=25, output_tokens=0)
        assert limit.usage == 2


def test_formula_input_includes_cache_tokens() -> None:
    with token_limit(1000, type="input") as limit:
        record_model_usage(
            ModelUsage(
                input_tokens=50,
                output_tokens=5,
                total_tokens=55,
                input_tokens_cache_read=20,
                input_tokens_cache_write=10,
            )
        )
        check_token_limit()
        # input = 50 + 20 + 10 = 80 (true prompt size, output excluded)
        assert limit.usage == 80


def test_formula_stacks_with_keyword_limits() -> None:
    with token_limit(1000) as outer:
        with token_limit(10, type="input * 0.5 + output") as inner:
            _consume_usage(input_tokens=10, output_tokens=2)

            # outer meters total (12); inner meters 10*0.5 + 2 = 7
            assert outer.usage == 12
            assert inner.usage == 7

            with pytest.raises(LimitExceededError) as exc_info:
                _consume_usage(input_tokens=0, output_tokens=4)

    assert exc_info.value.source is inner


@pytest.mark.parametrize(
    "formula",
    [
        "foo",
        "input +",
        "input ** 2",
        "min(input, output)",
        "__import__('os')",
        "1e309",  # non-finite constant (float overflow to inf)
    ],
)
def test_token_limit_rejects_invalid_formula(formula: str) -> None:
    with pytest.raises(ValueError):
        token_limit(10, type=formula)


def test_token_limit_formula_non_finite_result() -> None:
    # a formula that evaluates to NaN/inf raises a controlled ValueError rather
    # than a raw OverflowError from math.floor()
    with pytest.raises(ValueError):
        with token_limit(10, type="1e308 * input"):
            _consume_usage(input_tokens=10, output_tokens=0)


def test_token_limit_formula_division_by_zero() -> None:
    with pytest.raises(ValueError):
        with token_limit(10, type="output / (input - input)"):
            _consume_usage(input_tokens=5, output_tokens=5)


def test_token_limit_type_defaults_to_all() -> None:
    with token_limit(10) as limit:
        assert limit.type == "all"

        with pytest.raises(LimitExceededError) as exc_info:
            _consume_usage(input_tokens=6, output_tokens=5)

    assert exc_info.value.message.startswith("Token limit exceeded")


@pytest.mark.parametrize(
    "value,expected",
    [
        ("500000", 500000),
        ("500k", 500_000),
        ("1m", 1_000_000),
        ("1.5m", 1_500_000),
        ("1b", 1_000_000_000),
        ("0", 0),
        ("all:500k", 500_000),
        ("output:1m", TokenLimit(tokens=1_000_000, type="output")),
        ("OUTPUT:1M", TokenLimit(tokens=1_000_000, type="output")),
        ("output: 500 k", TokenLimit(tokens=500_000, type="output")),
        (
            "(input*0.1)+output:1m",
            TokenLimit(tokens=1_000_000, type="(input*0.1)+output"),
        ),
        (
            "input + output : 500k",
            TokenLimit(tokens=500_000, type="input + output"),
        ),
    ],
)
def test_parse_token_limit(value: str, expected: int | TokenLimit) -> None:
    assert parse_token_limit(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "abc", "-5", "output:", "1.5", "1.0001k", "output", "5t", "k", "foo:1m"],
)
def test_parse_token_limit_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        parse_token_limit(value)


def test_resolve_token_limit() -> None:
    assert resolve_token_limit(None) is None
    assert resolve_token_limit(500) == 500
    assert resolve_token_limit("output:1m") == TokenLimit(
        tokens=1_000_000, type="output"
    )
    # a TokenLimit metering all tokens collapses to a plain int
    assert resolve_token_limit(TokenLimit(tokens=500, type="all")) == 500


def test_token_limit_fields() -> None:
    assert token_limit_fields(None) == (None, None)
    assert token_limit_fields(500) == (500, None)
    assert token_limit_fields("all:1m") == (1_000_000, None)
    assert token_limit_fields("output:1m") == (1_000_000, "output")
    assert token_limit_fields(TokenLimit(tokens=5, type="output")) == (5, "output")
    assert token_limit_fields(TokenLimit(tokens=5, type="all")) == (5, None)


def _counting_model(calls: list[list[ChatMessage]]) -> Model:
    """A model which uses one token per call and records each provider call."""

    def outputs(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append(input)
        output = ModelOutput.from_content("mockllm/model", "hello")
        output.usage = ModelUsage(total_tokens=1)
        return output

    return get_model("mockllm/model", custom_outputs=outputs)


async def test_generate_refused_when_token_limit_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(10) as limit:
        record_model_usage(ModelUsage(total_tokens=10))
        with pytest.raises(LimitExceededError) as exc_info:
            await model.generate("")

    assert calls == []
    assert exc_info.value.type == "token"
    assert exc_info.value.value == 10
    assert exc_info.value.limit == 10
    assert exc_info.value.source is limit
    assert exc_info.value.message == "Token limit reached. value: 10; limit: 10"
    assert limit.usage == 10


async def test_generate_dispatched_when_token_limit_not_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(10) as limit:
        record_model_usage(ModelUsage(total_tokens=9))
        await model.generate("")
        assert len(calls) == 1
        assert limit.usage == 10

        # usage now equals the limit, so the next call is refused
        with pytest.raises(LimitExceededError):
            await model.generate("")
        assert len(calls) == 1


async def test_generate_dispatched_when_token_limit_suspended() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(10) as limit:
        record_model_usage(ModelUsage(total_tokens=10))
        with suspend_token_limit():
            await model.generate("")

    assert len(calls) == 1
    assert limit.usage == 10


async def test_generate_refused_when_outer_token_limit_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(10) as outer:
        record_model_usage(ModelUsage(total_tokens=10))
        with token_limit(100) as inner:
            with pytest.raises(LimitExceededError) as exc_info:
                await model.generate("")

    assert calls == []
    assert exc_info.value.source is outer
    assert inner.usage == 0


async def test_generate_cache_hit_served_when_token_limit_reached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(1) as limit:
        await model.generate("cached", cache=True)
        assert len(calls) == 1
        assert limit.usage == 1

        # a cache hit sends nothing, so it is served at the limit
        output = await model.generate("cached", cache=True)
        assert output.completion == "hello"
        assert len(calls) == 1

        # a cache miss would be sent, so it is refused
        with pytest.raises(LimitExceededError):
            await model.generate("not cached", cache=True)
        assert len(calls) == 1


async def test_generate_cache_hit_raises_a_token_limit_already_exceeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(2) as limit:
        await model.generate("cached", cache=True)
        # another call takes the limit past its budget
        record_model_usage(ModelUsage(total_tokens=2))
        with pytest.raises(LimitExceededError) as exc_info:
            await model.generate("cached", cache=True)

    # served from the cache, then checked
    assert len(calls) == 1
    assert exc_info.value.source is limit
    assert exc_info.value.value == 3


async def test_native_compaction_without_usage_raises_a_limit_exceeded_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def compact(*args: Any) -> tuple[list[ChatMessage], ModelUsage | None]:
        # a concurrent call takes the limit past its budget
        record_model_usage(ModelUsage(total_tokens=2))
        return [ChatMessageUser(content="compacted")], None

    monkeypatch.setattr(mockllm.MockLLM, "compact", compact)
    model = get_model("mockllm/model")

    with token_limit(1) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            await model.compact([ChatMessageUser(content="hi")], [])

    assert exc_info.value.source is limit


async def test_generate_refused_with_every_limit_reached() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(1) as tokens, turn_limit(1) as turns:
        await model.generate("")
        with pytest.raises(LimitExceededError) as exc_info:
            await model.generate("")

    assert len(calls) == 1
    assert [limit.source for limit in exc_info.value.limits] == [tokens, turns]


async def test_suspended_call_is_not_refused_by_reached_token_turn_or_cost_limits() -> (
    None
):
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with token_limit(1), turn_limit(1), cost_limit(0.01), message_limit(2):
        record_model_usage(ModelUsage(total_tokens=1))
        record_turn()
        record_model_cost(0.01)
        with suspend_limits():
            await model.generate("")
            assert len(calls) == 1
            # a reached message limit still refuses it
            with pytest.raises(LimitExceededError) as exc_info:
                await model.generate([ChatMessageUser(content="hi")] * 2)

    assert len(calls) == 1
    assert exc_info.value.type == "message"


class _ClosedGate(_CostLimit):
    """A cost node that refuses every call it is checked for."""

    def _check_self(self, raise_for_equal: bool = False) -> None:
        raise LimitExceededError("custom", value=0, limit=0, source=self)


async def test_suspended_call_skips_a_cost_node_that_always_raises() -> None:
    calls: list[list[ChatMessage]] = []
    model = _counting_model(calls)

    with _ClosedGate(None) as gate:
        with suspend_limits():
            await model.generate("")
        with pytest.raises(LimitExceededError) as exc_info:
            await model.generate("")

    assert len(calls) == 1
    assert exc_info.value.source is gate


async def test_generate_dispatched_on_retry_when_token_limit_not_reached() -> None:
    calls: list[list[ChatMessage]] = []

    with token_limit(10) as limit:
        await generate_with_retry_boundary(calls, lambda: None)

    assert len(calls) == 2
    assert limit.usage == 1


async def test_generate_retry_refused_when_token_limit_reached_in_on_stream() -> None:
    calls: list[list[ChatMessage]] = []
    transcript = Transcript()
    init_transcript(transcript)

    with token_limit(1) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            await generate_with_retry_boundary(
                calls, lambda: record_model_usage(ModelUsage(total_tokens=1))
            )

    # only the failed first attempt reached the provider
    assert len(calls) == 1
    assert exc_info.value.source is limit
    assert limit.usage == 1

    # the retry's pending event is completed with the limit error
    events = [e for e in transcript.events if isinstance(e, ModelEvent)]
    assert len(events) == 2
    assert not events[1].pending
    assert events[1].error is not None and "Token limit reached" in events[1].error


def _consume_tokens(total_tokens: int) -> None:
    record_model_usage(ModelUsage(total_tokens=total_tokens))
    check_token_limit()


def _consume_usage(input_tokens: int, output_tokens: int) -> None:
    record_model_usage(
        ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        )
    )
    check_token_limit()
