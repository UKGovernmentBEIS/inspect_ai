import json
from pathlib import Path
from typing import NamedTuple

import anyio
from tenacity import Future, RetryError
from test_helpers.utils import failing_solver_deterministic, identity_solver

from inspect_ai import Task, eval
from inspect_ai._eval.task.run import (
    InvalidatedPrior,
    PreviousError,
    eval_log_sample_source,
)
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.log import EvalLog, read_eval_log, recompute_metrics
from inspect_ai.log._edit import ProvenanceData
from inspect_ai.scorer import (
    CORRECT,
    INCORRECT,
    Score,
    Scorer,
    Target,
    accuracy,
    mean,
    scorer,
    stderr,
)
from inspect_ai.solver import Generate, TaskState, solver
from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint
from inspect_ai.util._checkpoint.resume import resolve_resume_checkpoint


@scorer(metrics=[mean(), stderr()])
def constant_scorer(value: float = 1.0) -> Scorer:
    """Trivial scorer that returns a fixed value, even on partial state."""

    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=value)

    return score


def _make_task(
    should_fail: list[bool],
    *,
    n_samples: int | None = None,
    score_on_error: bool | None = None,
    fail_on_error: bool | float | None = None,
) -> Task:
    samples = n_samples if n_samples is not None else len(should_fail)
    return Task(
        dataset=MemoryDataset(
            [Sample(id=i + 1, input="hi", target="hi") for i in range(samples)]
        ),
        solver=failing_solver_deterministic(should_fail),
        scorer=constant_scorer(),
        score_on_error=score_on_error,
        fail_on_error=fail_on_error,
    )


def _checkpoint_json(checkpoint_id: int, trigger: str) -> str:
    return json.dumps(
        {
            "checkpoint_id": checkpoint_id,
            "trigger": trigger,
            "turn": checkpoint_id,
            "created_at": "2026-04-26T14:23:11Z",
            "duration_ms": 0,
            "size_bytes": 0,
            "host": {
                "snapshot_id": f"snap-{checkpoint_id}",
                "size_bytes": 0,
                "duration_ms": 0,
            },
            "sandboxes": {},
        }
    )


@solver
def solver_that_raises_on_sample_2():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == 2:
            raise RuntimeError("boom")
        state.metadata["ran"] = True
        return state

    return solve


class _ProviderClientError(Exception):
    """Google-shaped 429: code/status/details separate, message missing."""

    def __init__(self) -> None:
        self.code = 429
        self.status = "RESOURCE_EXHAUSTED"
        self.message = None
        self.details = {
            "error": {
                "status": self.status,
                "details": [
                    {
                        "violations": [
                            {
                                "quotaMetric": "generativelanguage.googleapis.com/"
                                "generate_content_free_tier_requests",
                                "quotaValue": "15",
                            }
                        ]
                    }
                ],
            }
        }
        super().__init__(f"{self.code} {self.status}. {self.details}")


@solver
def solver_that_exhausts_retries_on_sample_2():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == 2:
            cause = _ProviderClientError()
            attempt: Future = Future(1)
            attempt.set_exception(cause)
            error = RetryError(attempt)
            error.__cause__ = cause
            raise error
        state.metadata["ran"] = True
        return state

    return solve


@scorer(metrics=[accuracy()])
def score_by_solver_completion() -> Scorer:
    """CORRECT only if the solver ran to completion (partial state → INCORRECT)."""

    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=CORRECT if state.metadata.get("ran") else INCORRECT)

    return score


@scorer(metrics=[accuracy()])
def raising_scorer(fail_ids: list[int]) -> Scorer:
    """Stands in for an external grader that raises on some samples."""

    async def score(state: TaskState, target: Target) -> Score:
        if state.sample_id in fail_ids:
            raise RuntimeError(f"grader unavailable for sample {state.sample_id}")
        return Score(value=CORRECT)

    return score


def test_completed_samples_independent_of_scorer_order():
    # a raising scorer leaves any earlier scorer's score on the errored sample,
    # so that sample still reaches the metrics input — which made
    # completed_samples (documented as "samples completed without error") vary
    # with where the raising scorer sat in the scorer list. Errored samples
    # must be counted out either way.
    def run(scorers: list[Scorer]) -> EvalLog:
        return eval(
            Task(
                dataset=MemoryDataset(
                    [Sample(id=i, input="hi", target="ok") for i in range(1, 5)]
                ),
                solver=identity_solver(),
                scorer=scorers,
            ),
            model="mockllm/model",
            fail_on_error=False,
            display="none",
        )[0]

    for log in (
        run([constant_scorer(), raising_scorer([2, 3])]),
        run([raising_scorer([2, 3]), constant_scorer()]),
    ):
        assert log.samples is not None
        assert sorted(str(s.id) for s in log.samples if s.error is not None) == [
            "2",
            "3",
        ]
        assert log.results is not None
        assert log.results.total_samples == 4
        assert log.results.completed_samples == 2


def test_recompute_metrics_preserves_completed_samples():
    # score edits (and `inspect score --action overwrite`) rebuild results from
    # the sample scores alone; without recounting the persisted per-sample
    # error state they silently restore the inflated, scorer-order-dependent
    # count that test_completed_samples_independent_of_scorer_order pins.
    log = eval(
        Task(
            dataset=MemoryDataset(
                [Sample(id=i, input="hi", target="ok") for i in range(1, 5)]
            ),
            solver=identity_solver(),
            scorer=[constant_scorer(), raising_scorer([2, 3])],
        ),
        model="mockllm/model",
        fail_on_error=False,
        display="none",
    )[0]

    assert log.results is not None
    assert log.results.completed_samples == 2

    recompute_metrics(log)

    assert log.results is not None
    assert log.results.total_samples == 4
    assert log.results.completed_samples == 2


def test_score_on_error_contributes_to_metrics():
    # 2 samples; sample 2's solver raises and is scored INCORRECT on its
    # partial state. With score_on_error=True that errored-but-scored sample
    # must contribute to metrics: accuracy 0.5 (1 correct / 2), not 1.0, and
    # scored_samples == 2 (not 1). See docs/handling-errors.qmd.
    log = eval(
        Task(
            dataset=MemoryDataset([Sample(id=1, input="hi"), Sample(id=2, input="hi")]),
            solver=solver_that_raises_on_sample_2(),
            scorer=score_by_solver_completion(),
        ),
        score_on_error=True,
        fail_on_error=False,
        display="none",
    )[0]

    assert log.results is not None
    score = log.results.scores[0]
    assert score.metrics["accuracy"].value == 0.5
    assert score.scored_samples == 2

    # sample 2 is still recorded as an error and scored INCORRECT
    assert log.samples is not None
    sample_2 = next(s for s in log.samples if s.id == 2)
    assert sample_2.error is not None
    assert sample_2.scores["score_by_solver_completion"].value == INCORRECT


def test_score_on_error_missing_provider_message_counts_sample(
    tmp_path: Path,
) -> None:
    # Exhausted retries wrapping a Google-shaped 429 whose message is
    # missing: the saved sample error must be nonempty provider text, and
    # the failed sample must still be scored and counted (accuracy 0.5,
    # not 1.0 from dropping it).
    log = eval(
        Task(
            dataset=MemoryDataset([Sample(id=1, input="hi"), Sample(id=2, input="hi")]),
            solver=solver_that_exhausts_retries_on_sample_2(),
            scorer=score_by_solver_completion(),
        ),
        score_on_error=True,
        fail_on_error=False,
        display="none",
        log_dir=str(tmp_path),
    )[0]

    saved = read_eval_log(log.location)
    assert saved.status == "success"
    assert saved.error is None
    assert saved.results is not None
    assert saved.results.completed_samples == 1
    score = saved.results.scores[0]
    assert score.metrics["accuracy"].value == 0.5
    assert score.scored_samples == 2

    assert saved.samples is not None
    sample_2 = next(s for s in saved.samples if s.id == 2)
    assert sample_2.error is not None
    assert sample_2.error.message.strip()
    assert "429 RESOURCE_EXHAUSTED" in sample_2.error.message
    assert "quota" in sample_2.error.message.lower()
    assert "RetryError" not in sample_2.error.message
    assert sample_2.scores is not None
    assert sample_2.scores["score_by_solver_completion"].value == INCORRECT
    error_events = [e for e in sample_2.events if e.event == "error"]
    assert error_events
    assert "429 RESOURCE_EXHAUSTED" in error_events[-1].error.message


def test_score_on_error_scorer_error_counts_sample_once():
    # sample 2's solver raises, then its score_on_error scoring raises too:
    # one errored sample, so fail_on_error=2 is not crossed. The logged
    # sample keeps the scorer's error.
    log = eval(
        Task(
            dataset=MemoryDataset([Sample(id=1, input="hi"), Sample(id=2, input="hi")]),
            solver=solver_that_raises_on_sample_2(),
            scorer=raising_scorer([2]),
        ),
        score_on_error=True,
        fail_on_error=2,
        display="none",
    )[0]

    assert log.status == "success"
    assert log.samples is not None
    sample_2 = next(s for s in log.samples if s.id == 2)
    assert sample_2.error is not None
    assert "grader unavailable for sample 2" in sample_2.error.message
    assert len([e for e in sample_2.events if e.event == "error"]) == 2


def test_score_on_error_basic():
    log = eval(_make_task([True]), score_on_error=True, fail_on_error=False)[0]
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_disabled_default_behavior():
    log = eval(_make_task([True]), fail_on_error=False)[0]
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert not sample.scores


def test_score_on_error_default_fail_on_error_marks_error():
    # default fail_on_error=True means any error fails the eval log status,
    # but with score_on_error the eval doesn't crash mid-run and the sample
    # is scored.
    log = eval(_make_task([True]), score_on_error=True)[0]
    assert log.status == "error"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_with_no_fail_on_error_clean_status():
    log = eval(_make_task([True]), score_on_error=True, fail_on_error=False)[0]
    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_with_threshold_below_fails():
    # 4 of 10 samples error (40%), threshold 70% → success, all errored scored
    should_fail = [True] * 4 + [False] * 6
    log = eval(
        _make_task(should_fail),
        score_on_error=True,
        fail_on_error=0.7,
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    errored = [s for s in log.samples if s.error is not None]
    assert len(errored) == 4
    for s in errored:
        assert s.scores is not None and len(s.scores) > 0


def test_score_on_error_with_threshold_above_fails():
    # 7 of 10 samples error (70%), threshold 30% → error, all errored still scored
    should_fail = [True] * 7 + [False] * 3
    log = eval(
        _make_task(should_fail),
        score_on_error=True,
        fail_on_error=0.3,
    )[0]
    assert log.status == "error"
    assert log.samples is not None
    errored = [s for s in log.samples if s.error is not None]
    assert len(errored) == 7
    for s in errored:
        assert s.scores is not None and len(s.scores) > 0


def test_score_on_error_with_retry_intermediate_not_scored():
    # 1 sample, solver fails twice, succeeds on third attempt: only the
    # successful final attempt is scored; intermediate errored attempts NOT scored.
    log = eval(
        _make_task([True, True, False], n_samples=1),
        score_on_error=True,
        retry_on_error=2,
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    assert len(sample.error_retries) == 2
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_with_retry_final_attempt_scored():
    # 1 sample, always-failing solver: after retries exhausted the final
    # attempt is scored.
    log = eval(
        _make_task([True, True, True], n_samples=1),
        score_on_error=True,
        retry_on_error=2,
        fail_on_error=False,
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert len(sample.error_retries) == 2
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_via_task_arg():
    log = eval(
        _make_task([True], score_on_error=True, fail_on_error=False),
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_eval_arg_overrides_task():
    # Task says score_on_error=False but eval call says True → eval wins
    task = _make_task([True], score_on_error=False, fail_on_error=False)
    log = eval(task, score_on_error=True)[0]
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is not None
    assert sample.scores is not None and len(sample.scores) > 0


def test_score_on_error_sample_source_seeds_retry_for_errored():
    # Run a real eval producing an errored-but-scored sample, then feed the
    # log to eval_log_sample_source — for an errored sample it returns a
    # PreviousError carrying the prior error's retry history (so eval_set
    # retries re-run it from scratch but seed error_retries with the prior
    # error, surfacing the retry on the re-run sample).
    log = eval(_make_task([True]), score_on_error=True, fail_on_error=False)[0]
    assert log.samples is not None
    errored_sample = log.samples[0]
    assert errored_sample.error is not None
    assert errored_sample.scores is not None and len(errored_sample.scores) > 0

    dataset = MemoryDataset([Sample(id=errored_sample.id, input="hi", target="hi")])
    source = eval_log_sample_source(log, None, dataset)

    async def call() -> object:
        return await source.lookup(errored_sample.id, errored_sample.epoch)

    result = anyio.run(call)
    assert isinstance(result, PreviousError)
    assert result.sample.id == errored_sample.id
    assert result.sample.error is not None
    assert result.sample.error.message == errored_sample.error.message


def test_resume_detection_when_checkpoint_exists(tmp_path: Path) -> None:
    # errored sample + checkpoint file on disk: the lookup carries the
    # error history, and `resolve_resume_checkpoint` — which `run_sample`
    # consults first, so a checkpoint resume outranks the error seed —
    # detects the checkpoint
    log = eval(_make_task([True]), score_on_error=True, fail_on_error=False)[0]
    assert log.samples is not None
    errored_sample = log.samples[0]

    eval_ckpt_dir = tmp_path / "eval.checkpoints"
    sample_dir = eval_ckpt_dir / f"{errored_sample.id}__{errored_sample.epoch}"
    sample_dir.mkdir(parents=True)
    (sample_dir / "ckpt-00001.json").write_text(_checkpoint_json(1, "turn"))

    dataset = MemoryDataset([Sample(id=errored_sample.id, input="hi", target="hi")])
    source = eval_log_sample_source(log, None, dataset, str(eval_ckpt_dir))

    class _Resolved(NamedTuple):
        lookup: object
        resume: object

    async def call() -> _Resolved:
        async with AsyncFilesystem():
            return _Resolved(
                lookup=await source.lookup(errored_sample.id, errored_sample.epoch),
                resume=await resolve_resume_checkpoint(
                    str(eval_ckpt_dir), errored_sample.id, errored_sample.epoch
                ),
            )

    lookup_result, resume = anyio.run(call)
    assert isinstance(lookup_result, PreviousError)
    assert isinstance(resume, ResumeCheckpoint)
    assert resume.attempt == "resume"


def test_resume_detection_scoring_resume_for_agent_complete_checkpoint(
    tmp_path: Path,
) -> None:
    log = eval(_make_task([True]), score_on_error=True, fail_on_error=False)[0]
    assert log.samples is not None
    errored_sample = log.samples[0]

    eval_ckpt_dir = tmp_path / "eval.checkpoints"
    sample_dir = eval_ckpt_dir / f"{errored_sample.id}__{errored_sample.epoch}"
    sample_dir.mkdir(parents=True)
    (sample_dir / "ckpt-00001.json").write_text(_checkpoint_json(1, "turn"))
    (sample_dir / "ckpt-00002.json").write_text(_checkpoint_json(2, "agent_complete"))

    async def call() -> object:
        async with AsyncFilesystem():
            return await resolve_resume_checkpoint(
                str(eval_ckpt_dir), errored_sample.id, errored_sample.epoch
            )

    resume = anyio.run(call)
    assert isinstance(resume, ResumeCheckpoint)
    assert resume.attempt == "resume_for_scoring"


def test_eval_log_sample_source_invalidated_yields_invalidated_prior() -> None:
    # an invalidated prior sample restarts from scratch: the lookup
    # signals it so the re-run discards the sample's copied checkpoints
    # instead of resuming from them
    log = eval(_make_task([False]), fail_on_error=False)[0]
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.error is None
    sample.invalidation = ProvenanceData(author="tester")

    dataset = MemoryDataset([Sample(id=sample.id, input="hi", target="hi")])
    source = eval_log_sample_source(log, None, dataset)

    async def call() -> object:
        return await source.lookup(sample.id, sample.epoch)

    assert isinstance(anyio.run(call), InvalidatedPrior)


def test_eval_log_sample_source_no_resume_when_sidecar_absent(tmp_path: Path) -> None:
    # errored sample + no sidecar → no checkpoint resume, so the factory
    # falls back to a PreviousError seeding the re-run's error_retries
    log = eval(_make_task([True]), score_on_error=True, fail_on_error=False)[0]
    assert log.samples is not None
    errored_sample = log.samples[0]

    eval_ckpt_dir = tmp_path / "eval.checkpoints"
    # intentionally do not create any sidecar

    dataset = MemoryDataset([Sample(id=errored_sample.id, input="hi", target="hi")])
    source = eval_log_sample_source(log, None, dataset, str(eval_ckpt_dir))

    async def call() -> object:
        async with AsyncFilesystem():
            return await source.lookup(errored_sample.id, errored_sample.epoch)

    result = anyio.run(call)
    assert isinstance(result, PreviousError)
    assert result.sample.error is not None
