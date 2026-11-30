"""What a sentinel inside Inspect records of what it did: each report's times, and the sample's and eval's `sentinel_stats`."""

from contextvars import copy_context
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import pytest

# the fake's in both cases below: the wait human() enters around a channel,
# which the inspect_sentinel the tests are checked against may not have
from test_helpers.fake_sentinel import channel_wait

from inspect_ai import Task, eval
from inspect_ai._sentinel._context import init_sentinel
from inspect_ai._sentinel._stats import sample_sentinel_stats, sample_tally
from inspect_ai.dataset import Sample
from inspect_ai.event import SentinelEvent, SpanBeginEvent, SpanEndEvent
from inspect_ai.log import EvalLog, EvalSample, merge_eval_log_shards, read_eval_log
from inspect_ai.log._sentinel_stats import (
    SentinelEvalStats,
    SentinelHumanReviewCounts,
    SentinelRemoteStats,
    SentinelStats,
    SentinelStepCounts,
    eval_sentinel_stats,
)
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model import Model, ModelOutput, get_model
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import Tool, tool
from inspect_ai.util._checkpoint.sample_runtime import (
    dump_sample_runtime,
    restore_sample_runtime,
)

# mypy checks the tests against inspect_sentinel's API; they run on the fake
if TYPE_CHECKING:
    from inspect_sentinel import (
        BeforeGenerate,
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Monitor,
        Observation,
        Protocol,
        monitor,
        protocol,
    )
else:
    from test_helpers.fake_sentinel import (
        BeforeGenerate,
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Monitor,
        Observation,
        Protocol,
        monitor,
        protocol,
    )

pytestmark = pytest.mark.usefixtures("fake_sentinel")


@tool
def addition() -> Tool:
    async def execute(x: int, y: int) -> str:
        """Add two numbers.

        Args:
            x: First number to add.
            y: Second number to add.
        """
        return str(x + y)

    return execute


@protocol
def st_by_turn() -> Protocol:
    """Reject the first call, change the second and let the third run."""

    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        turn = step.call.arguments["y"]
        if turn == 1:
            return Decision.reject("no", message="no")
        if turn == 2:
            modified = replace(step.call, arguments={"x": 5, "y": 5})
            return Decision(action="modify", modified=modified, explanation="changed")
        return Decision.proceed()

    return decide


@monitor
def st_slow(seconds: float) -> Monitor:
    async def check(context: Context, step: BeforeToolCall) -> Observation | None:
        await anyio.sleep(seconds)
        return Observation.score(0.5, f"took {seconds}s")

    return check


@protocol
def st_raises() -> Protocol:
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        raise RuntimeError("protocol exploded")

    return decide


@protocol
def st_hangs() -> Protocol:
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        await anyio.sleep(60)
        return None

    return decide


def stats_task(sentinel: Any, samples: int = 1) -> Task:
    return Task(
        dataset=[Sample(input="Add.", target="2") for _ in range(samples)],
        solver=[use_tools(addition()), generate()],
        sentinel=sentinel,
        name="stats",
    )


def agent_model(turns: int, samples: int) -> Model:
    outputs = [
        ModelOutput.for_tool_call(
            "mockllm/model",
            tool_name="addition",
            tool_arguments={"x": 1, "y": turn + 1},
        )
        for turn in range(turns)
    ]
    outputs.append(ModelOutput.from_content("mockllm/model", content="done"))
    return get_model("mockllm/model", custom_outputs=outputs * samples, memoize=False)


def run(sentinel: Any, turns: int = 1, samples: int = 1, **kwargs: Any) -> EvalLog:
    task = stats_task(sentinel, samples)
    return eval(task, model=agent_model(turns, samples), **kwargs)[0]


def only_sample(log: EvalLog) -> EvalSample:
    assert log.samples
    [sample] = log.samples
    return sample


def sentinel_events(sample: EvalSample) -> list[SentinelEvent]:
    return [e for e in sample.events if isinstance(e, SentinelEvent)]


def test_a_sample_counts_its_steps_and_decisions() -> None:
    log = run(st_by_turn(), turns=3)
    sample = only_sample(log)

    assert sample.sentinel_stats == {
        "st_by_turn": SentinelStats(
            steps={"tool_call": SentinelStepCounts(total=3, judged=3)},
            actions={"reject": 1, "modify": 1, "proceed": 1},
            human_reviews=SentinelHumanReviewCounts(),
        )
    }
    assert sample.summary().sentinel_stats == sample.sentinel_stats


@pytest.mark.parametrize("log_samples", [True, False])
def test_the_eval_adds_up_its_samples(log_samples: bool) -> None:
    log = run(st_by_turn(), turns=3, samples=2, log_samples=log_samples)

    assert log.stats.sentinel_stats == {
        "st_by_turn": SentinelEvalStats(
            steps={"tool_call": SentinelStepCounts(total=6, judged=6)},
            actions={"reject": 2, "modify": 2, "proceed": 2},
            human_reviews=SentinelHumanReviewCounts(),
            samples=2,
        )
    }


def test_a_list_is_counted_under_the_root_that_runs_it() -> None:
    sample = only_sample(run([st_slow(0), st_by_turn()]))

    assert sample.sentinel_stats is not None
    assert list(sample.sentinel_stats) == ["concurrent"]
    stats = sample.sentinel_stats["concurrent"]
    assert stats.steps == {"tool_call": SentinelStepCounts(total=1, judged=1)}
    assert stats.actions == {"reject": 1}


def test_a_sentinel_that_raises_counts_its_step_as_unjudged() -> None:
    log = run(st_raises())
    sample = only_sample(log)

    assert sample.sentinel_stats is not None
    stats = sample.sentinel_stats["st_raises"]
    assert stats.steps == {
        "tool_call": SentinelStepCounts(total=1, judged=0, unjudged={"error": 1})
    }
    assert stats.actions == {}
    assert stats.complete

    # the root's error event is timed from when the step's judging started
    [error] = [e for e in sentinel_events(sample) if e.status == "error"]
    assert error.path == ""
    assert error.completed is not None
    assert error.working_time is not None
    assert error.timestamp <= error.completed


def test_a_step_cancelled_by_a_time_limit_leaves_the_sample_incomplete() -> None:
    log = run(st_hangs(), time_limit=1)
    sample = only_sample(log)

    assert sample.limit is not None and sample.limit.type == "time"
    assert sample.sentinel_stats is not None
    stats = sample.sentinel_stats["st_hangs"]
    assert stats.steps == {
        "tool_call": SentinelStepCounts(total=1, judged=0, unjudged={"cancelled": 1})
    }
    assert not stats.complete
    assert stats.incomplete_reason == "cancelled while its sentinel was judging a step"
    assert sample.summary().sentinel_stats == sample.sentinel_stats

    # the eval leaves the sample out of its totals, and says so
    assert log.stats.sentinel_stats == {
        "st_hangs": SentinelEvalStats(incomplete_samples=1)
    }


def test_no_sentinel_records_no_stats() -> None:
    log = run(None)

    assert only_sample(log).sentinel_stats is None
    assert log.stats.sentinel_stats is None


def test_each_report_is_timed_from_when_its_function_started() -> None:
    sample = only_sample(
        run({"slow": st_slow(0.2), "fast": st_slow(0.01), "decide": st_by_turn()})
    )

    reports = {
        (e.path, e.function): e
        for e in sentinel_events(sample)
        if e.status == "reported"
    }
    slow = reports[("slow", "check")]
    fast = reports[("fast", "check")]
    for event in reports.values():
        assert event.completed is not None
        assert event.working_time is not None
        assert event.timestamp <= event.completed
    assert slow.working_time is not None and slow.working_time >= 0.2
    assert slow.completed is not None
    assert (slow.completed - slow.timestamp).total_seconds() >= 0.2
    # each is timed on its own, not from the gaps between reports
    assert fast.working_time is not None and fast.working_time < 0.2

    # each report lies inside its step's span
    [begin] = [
        e
        for e in sample.events
        if isinstance(e, SpanBeginEvent) and e.type == "sentinel"
    ]
    [end] = [
        e for e in sample.events if isinstance(e, SpanEndEvent) and e.id == begin.id
    ]
    for event in reports.values():
        assert event.completed is not None
        assert begin.timestamp <= event.timestamp
        assert event.completed <= end.timestamp


def test_a_report_is_untimed_where_the_sentinel_does_not_say_when_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # an inspect_sentinel from before the runner said when a function runs
    from inspect_ai._sentinel import _dispatch

    monkeypatch.delattr(_dispatch._Recorder, "began")
    monkeypatch.delattr(_dispatch._Recorder, "ended")
    sample = only_sample(run(st_by_turn()))

    [event] = sentinel_events(sample)
    assert event.completed is None
    assert event.working_time is None
    assert sample.sentinel_stats is not None
    assert sample.sentinel_stats["st_by_turn"].actions == {"reject": 1}


@protocol
def st_asks_a_channel(answers: bool) -> Protocol:
    # as human() asks a person through a channel, without the host
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        async with channel_wait():
            await anyio.sleep(0.1)
            if not answers:
                raise RuntimeError("the channel failed")
        return Decision.proceed()

    return decide


@pytest.mark.parametrize(
    "answers, reviews",
    [
        (True, SentinelHumanReviewCounts(total=1, answered=1)),
        (False, SentinelHumanReviewCounts(total=1, cancelled=1)),
    ],
)
def test_a_question_asked_through_a_channel_is_counted_and_its_wait_is_not_working_time(
    answers: bool, reviews: SentinelHumanReviewCounts
) -> None:
    sample = only_sample(run(st_asks_a_channel(answers)))

    assert sample.sentinel_stats is not None
    assert sample.sentinel_stats["st_asks_a_channel"].human_reviews == reviews
    for event in sentinel_events(sample):
        assert event.working_time is not None and event.working_time < 0.1


def _judged_a_step_then_resumed(dumped_while_judging: bool) -> Any:
    """Count a step, checkpoint, and return the checkpoint's runtime, as the attempt a resume restores from does."""
    init_sentinel(st_by_turn())
    init_transcript(Transcript())
    tally = sample_tally()
    assert tally is not None
    tally.step("tool_call").judged("reject")
    if dumped_while_judging:
        tally.step("tool_call")
    dumped = dump_sample_runtime()
    # the resumed attempt starts with a new transcript
    init_transcript(Transcript())
    return dumped


@pytest.mark.parametrize("check", [True, False], ids=["resume", "resume_for_scoring"])
def test_a_resumed_sample_carries_on_from_its_checkpoint_s_counts(check: bool) -> None:
    def resumed() -> dict[str, SentinelStats] | None:
        restore_sample_runtime(_judged_a_step_then_resumed(False), check=check)
        return sample_sentinel_stats()

    assert copy_context().run(resumed) == {
        "st_by_turn": SentinelStats(
            steps={"tool_call": SentinelStepCounts(total=1, judged=1)},
            actions={"reject": 1},
            human_reviews=SentinelHumanReviewCounts(),
        )
    }


@pytest.mark.parametrize(
    "dumped_while_judging, recorded, reason",
    [
        (True, True, "checkpointed while its sentinel was judging a step"),
        (False, False, "a checkpoint that didn't record its sentinel's counts"),
    ],
    ids=["judging", "unrecorded"],
)
def test_a_resume_that_cannot_carry_the_counts_on_leaves_them_incomplete(
    dumped_while_judging: bool, recorded: bool, reason: str
) -> None:
    def resumed() -> dict[str, SentinelStats] | None:
        dumped = _judged_a_step_then_resumed(dumped_while_judging)
        if not recorded:
            # a checkpoint from before Inspect recorded them
            del dumped["sentinel_stats"]
        restore_sample_runtime(dumped, check=False)
        return sample_sentinel_stats()

    stats = copy_context().run(resumed)
    assert stats is not None
    assert not stats["st_by_turn"].complete
    assert reason in (stats["st_by_turn"].incomplete_reason or "")


def test_an_eval_adds_up_every_count_of_its_complete_samples() -> None:
    guard = SentinelStats(
        steps={
            "tool_call": SentinelStepCounts(total=2, judged=1, unjudged={"error": 1})
        },
        actions={"reject": 1},
        human_reviews=SentinelHumanReviewCounts(total=1, answered=1),
        remote=SentinelRemoteStats(
            proxy_url="http://proxy",
            version=1,
            release="whole",
            model_calls=3,
            unrecorded_calls=1,
        ),
    )
    total = eval_sentinel_stats(
        [
            {"guard": guard},
            {"guard": guard},
            {"guard": SentinelStats(complete=False, incomplete_reason="cancelled")},
            None,
        ]
    )

    assert total == {
        "guard": SentinelEvalStats(
            steps={
                "tool_call": SentinelStepCounts(
                    total=4, judged=2, unjudged={"error": 2}
                )
            },
            actions={"reject": 2},
            human_reviews=SentinelHumanReviewCounts(total=2, answered=2),
            model_calls=6,
            unrecorded_calls=2,
            samples=2,
            incomplete_samples=1,
        )
    }
    assert eval_sentinel_stats([None, {}]) is None


@protocol
def st_each_generate() -> Protocol:
    async def decide(
        context: Context, step: BeforeGenerate, escalations: Escalations
    ) -> Decision | None:
        return Decision.proceed()

    return decide


def test_merged_shards_add_up_their_samples(tmp_path: Path) -> None:
    shards = tmp_path / "2026-10-16T10-00-00-00-00_stats_Zx7Run1Id.shards"
    task = Task(
        dataset=[Sample(input="Say hi.") for _ in range(3)],
        solver=generate(),
        sentinel=st_each_generate(),
        name="stats",
    )
    for shard, ids in (("0", [1]), ("1", [2, 3])):
        eval(
            task,
            model="mockllm/model",
            sample_id=ids,
            log_dir=str(shards / shard),
            display="none",
        )

    result = merge_eval_log_shards(f"{shards}/", task)

    assert result.written
    expected = {
        "st_each_generate": SentinelEvalStats(
            steps={"model_input": SentinelStepCounts(total=3, judged=3)},
            actions={"proceed": 3},
            human_reviews=SentinelHumanReviewCounts(),
            samples=3,
        )
    }
    assert result.log.stats.sentinel_stats == expected
    assert result.log.location is not None
    assert read_eval_log(result.log.location).stats.sentinel_stats == expected
