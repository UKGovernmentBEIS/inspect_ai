"""Dump/restore of sample-root limit usage and related runtime across resume."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from pydantic import JsonValue
from test_helpers.limits import priced_models

from inspect_ai import Task, eval_async
from inspect_ai._util._async import tg_collect
from inspect_ai._util.working import (
    init_sample_working_time,
    report_sample_waiting_time,
    sample_waiting_time,
    sample_working_time,
)
from inspect_ai.agent import as_solver, react
from inspect_ai.event import SampleLimitEvent
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model import (
    ChatMessage,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model import (
    init_sample_model_data,
    sample_model_fallbacks_context_var,
    sample_model_usage,
    sample_role_usage,
)
from inspect_ai.model._model_output import ModelUsage
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import TaskState
from inspect_ai.tool import Tool, ToolCall, ToolChoice, ToolInfo, tool
from inspect_ai.util._checkpoint.sample_runtime import (
    dump_sample_runtime,
    restore_sample_runtime,
)
from inspect_ai.util._limit import (
    LimitExceededError,
    check_limits,
    cost_limit,
    record_model_cost,
    record_model_usage,
    record_turn,
    time_limit,
    token_limit,
    turn_limit,
    working_limit,
    working_limit_exceeded,
)


def test_restore_absent_runtime_is_noop() -> None:
    """A checkpoint without sample_runtime.json leaves live usage unchanged."""
    with token_limit(100) as limit:
        record_model_usage(ModelUsage(total_tokens=5))
        restore_sample_runtime(None, check=False)
        assert limit.usage == 5


def test_restore_reseeds_token_cost_turn_usage() -> None:
    """Token/cost/turn usage after restore matches the snapshot, not zero."""
    with (
        token_limit(100, type="output") as dumped_token,
        cost_limit(10.0),
        turn_limit(20),
    ):
        record_model_usage(
            ModelUsage(input_tokens=10, output_tokens=3, total_tokens=13)
        )
        record_model_cost(1.25)
        record_turn()
        record_turn()
        payload = dump_sample_runtime()
        assert dumped_token.usage == 3  # metered (output); payload must keep raw

    with (
        token_limit(100, type="output") as token,
        cost_limit(10.0) as cost,
        turn_limit(20) as turns,
    ):
        restore_sample_runtime(payload, check=False)
        restored = dump_sample_runtime()
        assert isinstance(restored, dict)
        token_usage = restored["token_usage"]
        assert isinstance(token_usage, dict)
        assert token_usage["input_tokens"] == 10
        assert token_usage["output_tokens"] == 3
        assert token_usage["total_tokens"] == 13
        assert token.usage == 3
        assert cost.usage == 1.25
        assert turns.usage == 2


def test_over_limit_seed_does_not_raise_until_check() -> None:
    """Seeding over-limit usage is silent; check=True raises after restore."""
    with token_limit(10):
        record_model_usage(ModelUsage(total_tokens=11))
        payload = dump_sample_runtime()

    with token_limit(10) as limit:
        restore_sample_runtime(payload, check=False)
        assert limit.usage == 11

    with token_limit(10), pytest.raises(LimitExceededError) as exc_info:
        restore_sample_runtime(payload, check=True)
    assert exc_info.value.type == "token"
    assert exc_info.value.value == 11
    assert exc_info.value.limit == 10


def test_over_cost_limit_raises_on_check() -> None:
    """Cost over-limit is silent on seed and raises from check=True."""
    with cost_limit(1.0):
        record_model_cost(1.5)
        payload = dump_sample_runtime()

    with cost_limit(1.0) as limit:
        restore_sample_runtime(payload, check=False)
        assert limit.usage == pytest.approx(1.5)

    with cost_limit(1.0), pytest.raises(LimitExceededError) as exc_info:
        restore_sample_runtime(payload, check=True)
    assert exc_info.value.type == "cost"


def test_over_turn_limit_raises_on_check() -> None:
    """Turn over-limit is silent on seed and raises from check=True."""
    with turn_limit(10):
        record_turn()
        record_turn()
        record_turn()
        payload = dump_sample_runtime()

    with turn_limit(2) as limit:
        restore_sample_runtime(payload, check=False)
        assert limit.usage == 3

    with turn_limit(2), pytest.raises(LimitExceededError) as exc_info:
        restore_sample_runtime(payload, check=True)
    assert exc_info.value.type == "turn"


async def test_time_remaining_does_not_charge_downtime() -> None:
    """Remaining time is limit minus fire-time elapsed; the dump-to-restore gap is not charged."""
    with time_limit(10.0) as limit:
        await anyio.sleep(0.15)
        payload = dump_sample_runtime()
        assert isinstance(payload, dict)
        elapsed = payload["time_elapsed"]
        assert isinstance(elapsed, (int, float))
        elapsed = float(elapsed)
        await anyio.sleep(0.25)
        restore_sample_runtime(payload, check=False)
        assert limit.usage == pytest.approx(elapsed, abs=0.05)
        assert limit.remaining == pytest.approx(10.0 - elapsed, abs=0.05)


class _Clock:
    """A fake sample clock."""

    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


async def test_working_restore_continues_from_snapshot() -> None:
    """Working/waiting continue from the snapshot; downtime is not working time.

    Covers a normal resume, then a scoring resume of the next attempt.
    """
    clock = _Clock()
    init_sample_working_time(clock(), clock)
    with working_limit(30.0):
        clock.advance(1.0)
        report_sample_waiting_time(0.4)
        clock.advance(0.2)
        payload = dump_sample_runtime()
    assert payload["sample_elapsed"] == pytest.approx(1.2)
    assert payload["working_elapsed"] == pytest.approx(0.8)
    assert payload["working_waiting"] == pytest.approx(0.4)

    # normal resume after 10 s of downtime, which is not charged
    clock.advance(10.0)
    init_sample_working_time(clock(), clock)
    with working_limit(30.0) as limit:
        restore_sample_runtime(payload, check=True)
        assert limit.usage == pytest.approx(0.8)
        clock.advance(2.0)
        assert limit.usage == pytest.approx(2.8)
        assert sample_working_time() == pytest.approx(2.8)
        assert sample_waiting_time() == 0.0
        payload = dump_sample_runtime()
    assert payload["sample_elapsed"] == pytest.approx(3.2)
    assert payload["working_elapsed"] == pytest.approx(2.8)

    # a scoring resume reports the prior working time but does not enforce it
    clock.advance(10.0)
    init_sample_working_time(clock(), clock)
    with working_limit(30.0) as limit:
        restore_sample_runtime(payload, check=False)
        clock.advance(1.0)
        assert limit.usage == pytest.approx(1.0)
        assert sample_working_time() == pytest.approx(3.8)
        payload = dump_sample_runtime()
    assert payload["sample_elapsed"] == pytest.approx(4.2)
    assert payload["working_elapsed"] == pytest.approx(3.8)


async def test_sample_elapsed_includes_time_before_restore() -> None:
    """``sample_elapsed`` counts the attempt's time before restore.

    ``time_elapsed`` comes from the time-limit node, whose origin restore
    resets, so with 5 s from earlier attempts, 10 s before restore and 2 s
    after it misses the 10 s. ``sample_elapsed`` reads 17.
    """
    clock = _Clock()
    init_sample_working_time(clock(), clock)
    with time_limit(None), working_limit(None) as limit:
        clock.advance(10.0)
        restore_sample_runtime(
            {"time_elapsed": 5.0, "sample_elapsed": 5.0, "working_elapsed": 5.0},
            check=True,
        )
        clock.advance(2.0)
        payload = dump_sample_runtime()
        assert limit.usage == pytest.approx(17.0)
    assert payload["sample_elapsed"] == pytest.approx(17.0)
    assert payload["working_elapsed"] == pytest.approx(17.0)
    assert payload["time_elapsed"] == pytest.approx(5.0, abs=0.5)


@pytest.mark.parametrize(
    "payload,prior_wall,prior_working",
    [
        # an old snapshot with a negative working time
        ({"time_elapsed": 10.0, "working_elapsed": -12.5}, 10.0, 0.0),
        # working time is clamped to the wall time
        ({"time_elapsed": 7.0, "working_elapsed": 9.0}, 7.0, 7.0),
        # no sample_elapsed or time_elapsed
        ({"working_elapsed": 8.0, "working_waiting": 2.0}, 10.0, 8.0),
        ({"working_elapsed": 8.0}, 8.0, 8.0),
        ({}, 0.0, 0.0),
        # sample_elapsed wins over time_elapsed
        (
            {"sample_elapsed": 20.0, "time_elapsed": 7.0, "working_elapsed": 9.0},
            20.0,
            9.0,
        ),
    ],
)
async def test_restore_prior_wall_and_working(
    payload: dict[str, float], prior_wall: float, prior_working: float
) -> None:
    clock = _Clock()
    init_sample_working_time(clock(), clock)
    with working_limit(None) as limit:
        restore_sample_runtime(dict(payload), check=True)
        assert limit.usage == pytest.approx(prior_working)
        assert sample_working_time() == pytest.approx(prior_working)
        dumped = dump_sample_runtime()
    assert dumped["sample_elapsed"] == pytest.approx(prior_wall)
    assert dumped["working_elapsed"] == pytest.approx(prior_working)
    assert dumped["working_waiting"] == pytest.approx(prior_wall - prior_working)


async def test_scoring_resume_does_not_seed_working_enforcement() -> None:
    """A scoring resume leaves working anchors fresh, so the monitor can't cancel it.

    ``monitor_working_limit`` polls ``working_limit_exceeded()`` every second
    with no attempt awareness; seeded anchors would cancel the plan task group
    of the very attempt that exists to score the sample.
    """
    with working_limit(30.0) as limit:
        restore_sample_runtime({"working_elapsed": 45.0}, check=False)
        assert limit.usage < 1.0
        assert working_limit_exceeded() is None


async def test_over_working_limit_raises_on_check() -> None:
    """A normal resume over the working budget reports it at hydrate, not ~1s later."""
    with working_limit(30.0):
        with pytest.raises(LimitExceededError) as exc_info:
            restore_sample_runtime({"working_elapsed": 45.0}, check=True)
        # the once-a-second monitor finds nothing to cancel the sample for
        assert working_limit_exceeded() is None
    assert exc_info.value.type == "working"


async def test_restore_keeps_waiting_time_attempt_local() -> None:
    """Prior waiting time does not follow the sample into the logged working time.

    ``create_eval_sample`` logs ``total_time - sample_waiting_time()``, where
    ``total_time`` is this attempt's wall clock. A restored cumulative waiting
    value drives that figure negative on a short resumed attempt.

    ``sample_waiting_time`` is a key older snapshots carry, so restore has to
    ignore it rather than merely stop writing it.
    """
    import time

    init_sample_working_time(time.monotonic())
    restore_sample_runtime(
        {
            "working_elapsed": 120.0,
            "working_waiting": 60.0,
            "sample_waiting_time": 60.0,
        },
        check=False,
    )
    assert sample_waiting_time() == 0.0
    # the working-time origin still carries the prior attempt, so event
    # `working_start` values keep climbing across attempts
    assert sample_working_time() == pytest.approx(120.0, abs=0.5)


async def test_scoring_resume_over_time_budget_is_not_cancelled() -> None:
    """A scoring resume of a sample whose time budget was spent still runs."""
    with time_limit(30) as limit:
        restore_sample_runtime({"time_elapsed": 45.0}, check=False)
        await anyio.sleep(0.05)
        assert limit.usage == pytest.approx(45.0, abs=0.5)


async def test_scoring_resume_retune_does_not_rearm_spent_deadline() -> None:
    """A live time_limit retune during a scoring resume does not re-arm the spent budget.

    ``set_sample_limit_override`` re-derives the deadline of every live time
    scope; the restored elapsed must stay out of that derivation, or a retune
    in the plan window cancels the very attempt that exists to score.
    """
    from inspect_ai.util._limit import message_limit
    from inspect_ai.util._limit_overrides import (
        reset_sample_limit_overrides,
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node = time_limit(30)
    try:
        with sample_limit_override_scope(
            "t-scoring",
            time=time_node,
            token=token_limit(None),
            message=message_limit(None),
        ):
            with time_node:
                restore_sample_runtime({"time_elapsed": 45.0}, check=False)
                set_sample_limit_override("t-scoring", "time_limit", 30)
                await anyio.sleep(0.05)
                assert time_node.usage == pytest.approx(45.0, abs=0.5)
    finally:
        reset_sample_limit_overrides()


async def test_resume_over_time_budget_raises_and_arms_nothing() -> None:
    """A normal resume over the time budget reports it at hydrate.

    Arming the spent deadline would cancel the sample at its next await,
    which can come before the agent has restored its state.
    """
    with time_limit(30) as limit:
        with pytest.raises(LimitExceededError) as exc_info:
            restore_sample_runtime({"time_elapsed": 45.0}, check=True)
        assert exc_info.value.type == "time"
        # an armed deadline would cancel the scope here
        await anyio.sleep(0.05)
        assert limit.usage == pytest.approx(45.0, abs=0.5)


async def test_resume_within_time_budget_has_only_what_is_left() -> None:
    """A normal resume charges the prior attempt against the deadline."""
    with pytest.raises(LimitExceededError) as exc_info:
        with time_limit(30):
            restore_sample_runtime({"time_elapsed": 29.95}, check=True)
            await anyio.sleep(1)
    assert exc_info.value.type == "time"


async def test_counted_limit_reported_before_time_cancellation() -> None:
    """Over on both tokens and time, the resume reports the token limit.

    Arming the deadline first would leave a cancellation pending while the
    token error unwinds through async frames.
    """
    payload: dict[str, JsonValue] = {
        "time_elapsed": 45.0,
        "token_usage": ModelUsage(total_tokens=1500).model_dump(mode="json"),
    }
    with time_limit(30), token_limit(1000):
        with pytest.raises(LimitExceededError) as exc_info:
            restore_sample_runtime(payload, check=True)
        assert exc_info.value.type == "token"
        # an armed deadline would cancel the scope here, and the time limit
        # would replace the token error on the way out
        await anyio.sleep(0.05)


async def test_time_elapsed_restore_sets_remaining() -> None:
    """Restoring a known elapsed value sets remaining to limit minus that elapsed."""
    with time_limit(100.0) as limit:
        payload = dump_sample_runtime()
        assert isinstance(payload, dict)
        payload["time_elapsed"] = 40.0
        restore_sample_runtime(payload, check=False)
        assert limit.usage == pytest.approx(40.0, abs=0.05)
        assert limit.remaining == pytest.approx(60.0, abs=0.05)


async def test_model_usage_restore_from_child_visible_on_outer() -> None:
    """In-place dict update from a child task is visible on the outer context."""
    init_sample_model_data()
    sample_model_usage()["mock"] = ModelUsage(total_tokens=1)
    sample_model_fallbacks_context_var.get()[("a", "b")] = 1

    payload = dump_sample_runtime()
    assert isinstance(payload, dict)
    payload["model_usage"] = {
        "mock": ModelUsage(total_tokens=42).model_dump(mode="json")
    }
    payload["model_fallbacks"] = [
        {"model": "a", "fallback_model": "b", "count": 3},
    ]

    async def restore_in_child() -> None:
        restore_sample_runtime(payload, check=False)

    await tg_collect([restore_in_child])
    assert sample_model_usage()["mock"].total_tokens == 42
    assert sample_model_fallbacks_context_var.get()[("a", "b")] == 3


def test_role_usage_round_trips() -> None:
    """Per-sample role usage is restored in place, not left empty."""
    init_sample_model_data()
    sample_role_usage()["solver"] = ModelUsage(total_tokens=7)
    payload = dump_sample_runtime()

    init_sample_model_data()
    assert sample_role_usage() == {}
    restore_sample_runtime(payload, check=False)
    assert sample_role_usage()["solver"].total_tokens == 7


def test_restored_token_root_at_its_budget_refuses_the_next_call() -> None:
    """A token root restored at exactly its budget refuses a call before dispatch."""
    with token_limit(10):
        record_model_usage(ModelUsage(total_tokens=10))
        with pytest.raises(LimitExceededError):
            check_limits(raise_for_equal=True)
        payload = dump_sample_runtime()

    calls: list[int] = []

    def outputs(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append(1)
        return ModelOutput.from_content("mockllm/model", "hello")

    model = get_model("mockllm/model", custom_outputs=outputs)

    async def generate_after_restore() -> None:
        with token_limit(10) as limit:
            restore_sample_runtime(payload, check=True)
            with pytest.raises(LimitExceededError) as exc_info:
                await model.generate("hi")
            assert exc_info.value.source is limit

    anyio.run(generate_after_restore)
    assert calls == []


def test_restore_over_every_budget_raises_the_token_limit_alone() -> None:
    """A normal restore checks token, cost and turn in turn; the token limit raises first."""
    with token_limit(100), cost_limit(10.0), turn_limit(10):
        record_model_usage(ModelUsage(total_tokens=11))
        record_model_cost(2.0)
        record_turn()
        record_turn()
        payload = dump_sample_runtime()

    transcript = Transcript()
    init_transcript(transcript)
    with token_limit(10) as token, cost_limit(1.0), turn_limit(1):
        with pytest.raises(LimitExceededError) as exc_info:
            restore_sample_runtime(payload, check=True)

    assert exc_info.value.source is token
    assert exc_info.value.limits == [exc_info.value]
    events = [e.type for e in transcript.events if isinstance(e, SampleLimitEvent)]
    assert events == ["token"]


@tool
def _spend_past_every_budget() -> Tool:
    async def execute() -> str:
        """Spend past the token, cost and turn budgets without a check."""
        record_model_usage(ModelUsage(total_tokens=100))
        record_model_cost(100.0)
        record_turn()
        record_turn()
        return "spent"

    return execute


@pytest.mark.slow
async def test_scoring_resume_over_spent_budgets_is_not_limited(
    tmp_path: Path,
) -> None:
    """A resume for scoring restores spent budgets without the sample's exit check.

    The first attempt's react agent spends past its token, cost and turn
    budgets in a tool called beside `submit`, so it completes; the sample's
    exit check records the limit and the scorer fails. The retry resumes
    for scoring with the spent usage restored: react makes no model call,
    and the sample is scored and not recorded as limited.
    """
    calls: list[int] = []
    scoring_runs = 0

    def outputs(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        calls.append(1)
        output = ModelOutput.for_tool_call(
            "mockllm/model", tool_name="_spend_past_every_budget", tool_arguments={}
        )
        output.message.tool_calls = [
            *(output.message.tool_calls or []),
            ToolCall(id="submit", function="submit", arguments={"answer": "done"}),
        ]
        output.usage = ModelUsage(total_tokens=1)
        return output

    @scorer(metrics=[accuracy()])
    def fails_once() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            nonlocal scoring_runs
            scoring_runs += 1
            if scoring_runs == 1:
                raise RuntimeError("scoring failed")
            return Score(value=1)

        return score

    with priced_models({"model": 1.0}):
        log = (
            await eval_async(
                Task(
                    solver=as_solver(react(tools=[_spend_past_every_budget()])),
                    scorer=fails_once(),
                    checkpoint=True,
                    token_limit=10,
                    cost_limit=1.0,
                    turn_limit=1,
                ),
                model=get_model("mockllm/model", custom_outputs=outputs),
                retry_on_error=1,
                log_dir=str(tmp_path / "logs"),
            )
        )[0]

    # the first attempt made the only model call and was recorded as limited
    assert calls == [1]
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error_retries is not None and len(sample.error_retries) == 1
    assert sample.error is None
    assert sample.limit is None
    assert sample.scores is not None
    assert sample.scores["fails_once"].value == 1
