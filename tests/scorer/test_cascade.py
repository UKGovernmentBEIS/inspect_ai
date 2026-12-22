import asyncio
import math
from typing import Literal, cast

import pytest

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import read_eval_log
from inspect_ai.scorer import (
    CORRECT,
    INCORRECT,
    PARTIAL,
    Score,
    Target,
    accuracy,
    cascade,
    scorer,
    stderr,
)
from inspect_ai.solver import TaskState

_STATE = cast(TaskState, None)  # stages below ignore state
_TARGET = Target(["x"])


def _stage(name: str, result: Score | None, calls: list[str]):
    """A stage scorer that records that it ran and returns a fixed result."""

    async def score(state: TaskState, target: Target) -> Score | None:
        calls.append(name)
        return result

    return score


def _run(scorer_fn) -> Score:
    return asyncio.run(scorer_fn(_STATE, _TARGET))


def test_first_correct_short_circuits():
    calls: list[str] = []
    fn = cascade(
        exact=_stage("exact", Score(value=CORRECT), calls),
        grader=_stage("grader", Score(value=CORRECT), calls),
    )
    result = _run(fn)
    assert calls == ["exact"]  # grader must not run
    assert result.value == CORRECT
    assert result.metadata["decided_by"] == "exact"
    assert result.metadata["cascade_values"] == {"exact": 1.0}
    assert list(result.metadata["cascade_values"].keys()) == ["exact"]


def test_falls_through_to_settling_stage():
    calls: list[str] = []
    fn = cascade(
        exact=_stage("exact", Score(value=INCORRECT), calls),
        grader=_stage("grader", Score(value=CORRECT), calls),
    )
    result = _run(fn)
    assert calls == ["exact", "grader"]
    assert result.value == CORRECT
    assert result.metadata["decided_by"] == "grader"
    assert result.metadata["cascade_values"] == {"exact": 0.0, "grader": 1.0}
    assert list(result.metadata["cascade_values"].keys()) == ["exact", "grader"]


def test_no_stage_settles_returns_last_scored():
    calls: list[str] = []
    fn = cascade(
        a=_stage("a", Score(value=INCORRECT), calls),
        b=_stage("b", Score(value=INCORRECT), calls),
    )
    result = _run(fn)
    assert calls == ["a", "b"]
    assert result.value == INCORRECT
    assert result.metadata["decided_by"] == "b"
    assert result.metadata["cascade_values"] == {"a": 0.0, "b": 0.0}
    assert list(result.metadata["cascade_values"].keys()) == ["a", "b"]


def test_declining_stage_is_skipped():
    calls: list[str] = []
    fn = cascade(
        a=_stage("a", None, calls),
        b=_stage("b", Score(value=INCORRECT), calls),
    )
    result = _run(fn)
    assert calls == ["a", "b"]
    assert result.value == INCORRECT
    assert result.metadata["decided_by"] == "b"
    assert result.metadata["cascade_values"] == {"b": 0.0}


def test_unscored_stage_is_skipped():
    calls: list[str] = []
    fn = cascade(
        a=_stage("a", Score.unscored(), calls),
        b=_stage("b", Score(value=CORRECT), calls),
    )
    result = _run(fn)
    # the unscored (nan) stage must not be reported as the decider
    assert result.value == CORRECT
    assert result.metadata["decided_by"] == "b"
    assert result.metadata["cascade_values"] == {"b": 1.0}


def test_all_declined_returns_unscored():
    calls: list[str] = []
    fn = cascade(
        a=_stage("a", None, calls),
        b=_stage("b", Score.unscored(), calls),
    )
    result = _run(fn)
    assert calls == ["a", "b"]
    assert math.isnan(cast(float, result.value))
    assert (result.metadata or {}).get("decided_by") is None
    assert "cascade_values" not in (result.metadata or {})


def test_middle_and_trailing_skipped_stages():
    calls: list[str] = []
    fn = cascade(
        a=_stage("a", Score(value=INCORRECT), calls),
        b=_stage("b", None, calls),
        c=_stage("c", Score.unscored(), calls),
        d=_stage("d", Score(value=PARTIAL), calls),
        e=_stage("e", None, calls),
    )
    result = _run(fn)
    assert calls == ["a", "b", "c", "d", "e"]
    assert result.value == PARTIAL
    assert result.metadata["decided_by"] == "d"
    assert result.metadata["cascade_values"] == {"a": 0.0, "d": 0.5}
    assert list(result.metadata["cascade_values"].keys()) == ["a", "d"]


def test_threshold_lets_partial_settle():
    calls: list[str] = []
    fn = cascade(
        threshold=0.5,
        a=_stage("a", Score(value=PARTIAL), calls),
        b=_stage("b", Score(value=CORRECT), calls),
    )
    result = _run(fn)
    assert calls == ["a"]  # partial (0.5) settles at threshold 0.5
    assert result.value == PARTIAL
    assert result.metadata["decided_by"] == "a"
    assert result.metadata["cascade_values"] == {"a": 0.5}


def test_default_threshold_partial_does_not_settle():
    calls: list[str] = []
    fn = cascade(
        a=_stage("a", Score(value=PARTIAL), calls),
        b=_stage("b", Score(value=CORRECT), calls),
    )
    result = _run(fn)
    assert calls == ["a", "b"]
    assert result.value == CORRECT
    assert result.metadata["decided_by"] == "b"
    assert result.metadata["cascade_values"] == {"a": 0.5, "b": 1.0}
    assert list(result.metadata["cascade_values"].keys()) == ["a", "b"]


def test_existing_metadata_is_preserved():
    calls: list[str] = []
    original = Score(value=CORRECT, metadata={"foo": "bar"})
    fn = cascade(a=_stage("a", original, calls))
    result = _run(fn)
    assert result.metadata["foo"] == "bar"
    assert result.metadata["decided_by"] == "a"
    assert result.metadata["cascade_values"] == {"a": 1.0}
    assert original.metadata == {"foo": "bar"}


def test_sub_scorer_score_not_mutated():
    # cascade must not write decided_by or cascade_values into the sub-scorer's
    # own Score, or a Score reused across samples would leak metadata between them.
    calls: list[str] = []
    original = Score(value=CORRECT)
    result = _run(cascade(a=_stage("a", original, calls)))
    assert result.metadata["decided_by"] == "a"
    assert result.metadata["cascade_values"] == {"a": 1.0}
    assert "decided_by" not in (original.metadata or {})
    assert "cascade_values" not in (original.metadata or {})


@scorer(metrics=[accuracy(), stderr()])
def _fixed(value):
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=value)

    return score


def test_cascade_as_task_scorer():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2"])],
        scorer=cascade(exact=_fixed(CORRECT), grader=_fixed(INCORRECT)),
    )
    log = eval(tasks=task, model="mockllm/model")[0]
    assert log.results is not None
    assert log.results.scores is not None
    assert len(log.results.scores) == 1
    cascade_score = log.results.scores[0]
    assert cascade_score.name == "cascade"
    assert all(m in cascade_score.metrics for m in ["accuracy", "stderr"])
    assert log.samples is not None
    sample_score = log.samples[0].scores["cascade"]
    assert sample_score.value == CORRECT
    assert sample_score.metadata["decided_by"] == "exact"
    assert sample_score.metadata["cascade_values"] == {"exact": 1.0}


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_cascade_values_survive_log_round_trip(
    tmp_path, log_format: Literal["eval", "json"]
):
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2"])],
        scorer=cascade(z_first=_fixed(INCORRECT), a_last=_fixed(CORRECT)),
    )
    eval_log = eval(
        tasks=task,
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format=log_format,
    )[0]
    assert eval_log.location is not None
    reloaded = read_eval_log(eval_log.location)
    assert reloaded.samples is not None
    assert reloaded.samples[0].scores is not None
    sample_score = reloaded.samples[0].scores["cascade"]
    assert sample_score.value == CORRECT
    assert sample_score.metadata is not None
    assert sample_score.metadata["decided_by"] == "a_last"
    assert sample_score.metadata["cascade_values"] == {"z_first": 0.0, "a_last": 1.0}
    assert list(sample_score.metadata["cascade_values"].keys()) == [
        "z_first",
        "a_last",
    ]
