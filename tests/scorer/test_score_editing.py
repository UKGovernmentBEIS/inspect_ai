"""Tests for score editing functionality."""

import json
from collections import UserDict
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from inspect_ai import Epochs, Task, eval_async, task
from inspect_ai._eval.score import score_async
from inspect_ai._util.constants import get_deserializing_context
from inspect_ai._util.registry import (
    ARG_DECODER_KEY,
    DisallowedRegistryArg,
    registry_arg,
)
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.event._score_edit import ScoreEditEvent
from inspect_ai.log import (
    EvalLog,
    exclude_samples,
    read_eval_log_async,
    read_eval_log_sample_async,
    write_eval_log_async,
)
from inspect_ai.log._edit import ProvenanceData
from inspect_ai.log._log import EvalMetricDefinition
from inspect_ai.log._metric import recompute_metrics
from inspect_ai.log._score import edit_score
from inspect_ai.scorer import (
    Metric,
    SampleScore,
    Score,
    Target,
    accuracy,
    aggregate,
    exact,
    grouped,
    includes,
    match,
    mean,
    metric,
    scorer,
    stderr,
    value_to_float,
)
from inspect_ai.scorer._metric import (
    UNREPLAYABLE_SENTINEL_KEY,
    VALUE_TO_FLOAT_ARG_KEYS,
    VALUE_TO_FLOAT_DECODER,
    ScoreEdit,
    as_metric_spec,
    score_is_excluded,
)
from inspect_ai.scorer._scorer import Scorer
from inspect_ai.solver import Generate, TaskState, solver
from inspect_ai.solver._solver import Solver


@scorer(metrics=[mean()])
def single_metric_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value=1)

    return score


@scorer(metrics=[accuracy()])
def accuracy_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value="C")

    return score


@scorer(metrics=[mean(), accuracy()])
def multi_metric_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value="C")

    return score


@task
def single_metric_task():
    return Task(
        dataset=MemoryDataset([Sample(input="") for _ in range(10)]),
        plan=[],
        scorer=single_metric_scorer(),
    )


@task
def accuracy_task():
    return Task(
        dataset=MemoryDataset([Sample(input="") for _ in range(10)]),
        plan=[],
        scorer=accuracy_scorer(),
    )


@task
def multi_metric_task():
    return Task(
        dataset=MemoryDataset([Sample(input="") for _ in range(8)]),
        plan=[],
        scorer=multi_metric_scorer(),
    )


def test_direct_score_mutation_no_history():
    """Test that directly mutating score doesn't affect history."""
    score = Score(value="C", explanation="Original")

    score.value = "I"
    score.explanation = "Updated"

    assert len(score.history) == 0
    assert score.value == "I"
    assert score.explanation == "Updated"


@scorer(metrics={"one": [mean()], "two": [mean()], "three": [mean()]})
def dict_metric_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value={"one": 1, "two": 2, "three": 3})

    return score


@task
def dict_metric_task():
    return Task(
        dataset=MemoryDataset([Sample(input="") for _ in range(6)]),
        plan=[],
        scorer=dict_metric_scorer(),
    )


@scorer(metrics=[mean()])
def first_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value=0.8)

    return score


@scorer(metrics=[mean(), accuracy()])
def second_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value="C")

    return score


@task
def multi_scorer_task():
    return Task(
        dataset=MemoryDataset([Sample(input="") for _ in range(4)]),
        plan=[],
        scorer=[first_scorer(), second_scorer()],
    )


@pytest.mark.anyio
async def test_recompute_single_metric():
    """Test recomputing single metric after score edits."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    assert log.results.scores[0].metrics["mean"].value == 1

    # Edit every other sample to 0
    for i, sample in enumerate(log.samples):
        if i % 2 == 0:
            continue
        edit = ScoreEdit(value=0)
        edit_score(
            log, sample.id, "single_metric_scorer", edit, recompute_metrics=False
        )

    recompute_metrics(log)
    assert log.results.scores[0].metrics["mean"].value == 0.5


@pytest.mark.anyio
async def test_recompute_dict_metrics():
    """Test recomputing dict-based metrics after score edits."""
    logs = await eval_async(dict_metric_task(), model="mockllm/model")
    log = logs[0]

    one_score = next(s for s in log.results.scores if s.name == "one")
    two_score = next(s for s in log.results.scores if s.name == "two")
    three_score = next(s for s in log.results.scores if s.name == "three")

    assert one_score.metrics["mean"].value == 1.0
    assert two_score.metrics["mean"].value == 2.0
    assert three_score.metrics["mean"].value == 3.0

    # Edit half of samples to change their dict values
    for i, sample in enumerate(log.samples):
        if i < 3:
            edit = ScoreEdit(value={"one": 10, "two": 20, "three": 30})
            edit_score(
                log,
                sample.id,
                "dict_metric_scorer",
                edit,
                recompute_metrics=False,
            )

    recompute_metrics(log)
    # Should be averages of original and new values
    one_score_after = next(s for s in log.results.scores if s.name == "one")
    two_score_after = next(s for s in log.results.scores if s.name == "two")
    three_score_after = next(s for s in log.results.scores if s.name == "three")

    assert one_score_after.metrics["mean"].value == 5.5  # (1*3 + 10*3) / 6
    assert two_score_after.metrics["mean"].value == 11.0  # (2*3 + 20*3) / 6
    assert three_score_after.metrics["mean"].value == 16.5  # (3*3 + 30*3) / 6


@pytest.mark.anyio
async def test_recompute_multiple_scorers_metrics():
    """Test recomputing metrics when multiple scorers are present."""
    logs = await eval_async(multi_scorer_task())
    log = logs[0]

    first_score_result = next(s for s in log.results.scores if s.name == "first_scorer")
    second_score_result = next(
        s for s in log.results.scores if s.name == "second_scorer"
    )

    assert first_score_result.metrics["mean"].value == 0.8
    assert second_score_result.metrics["mean"].value == 1.0
    assert second_score_result.metrics["accuracy"].value == 1.0

    # Edit first scorer values in half the samples
    for i, sample in enumerate(log.samples):
        if i < 2:
            edit = ScoreEdit(value=0.2)
            edit_score(
                log,
                sample.id,
                "first_scorer",
                edit,
                recompute_metrics=False,
            )

    # Edit second scorer values in different samples
    for i, sample in enumerate(log.samples):
        if i >= 2:
            edit = ScoreEdit(value="I")
            edit_score(
                log,
                sample.id,
                "second_scorer",
                edit,
                recompute_metrics=False,
            )

    recompute_metrics(log)

    # Check updated metrics
    first_score_result = next(s for s in log.results.scores if s.name == "first_scorer")
    second_score_result = next(
        s for s in log.results.scores if s.name == "second_scorer"
    )

    assert first_score_result.metrics["mean"].value == 0.5  # (0.2*2 + 0.8*2) / 4
    assert (
        second_score_result.metrics["mean"].value == 0.5
    )  # (1.0*2 + 0.0*2) / 4 = 0.5 since "C"->1.0, "I"->0.0
    assert (
        second_score_result.metrics["accuracy"].value == 0.5
    )  # 2 correct, 2 incorrect


@pytest.mark.anyio
async def test_recompute_custom_reducers():
    """Test recomputing metrics with custom reducers."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    assert log.results.scores[0].metrics["mean"].value == 1.0

    # Edit some samples to different values
    edit_values = [0.5, 2.0, 1.5]
    for i, value in enumerate(edit_values):
        edit = ScoreEdit(value=value)
        edit_score(
            log,
            log.samples[i].id,
            "single_metric_scorer",
            edit,
            recompute_metrics=False,
        )

    # Set up custom reducer
    log.eval.config.epochs_reducer = ["max"]
    recompute_metrics(log)

    # With max_score reducer applied to single epoch, it returns the computed metric
    # Mean = (0.5 + 2.0 + 1.5 + 7*1.0) / 10 = 11.0 / 10 = 1.1
    # Max reducer on single epoch: max([1.1]) = 1.1
    assert log.results.scores[0].metrics["mean"].value == 1.1


@pytest.mark.anyio
async def test_recompute_multiple_metrics():
    """Test recomputing multiple metrics on same scorer."""
    logs = await eval_async(multi_metric_task(), model="mockllm/model")
    log = logs[0]

    assert log.results.scores[0].metrics["mean"].value == 1.0
    assert log.results.scores[0].metrics["accuracy"].value == 1.0

    # Edit half to incorrect/zero
    for i, sample in enumerate(log.samples):
        if i < 4:
            edit = ScoreEdit(
                value="I"
            )  # This becomes 0 for mean, incorrect for accuracy
            edit_score(
                log,
                sample.id,
                "multi_metric_scorer",
                edit,
                recompute_metrics=False,
            )

    recompute_metrics(log)
    assert log.results.scores[0].metrics["mean"].value == 0.5
    assert log.results.scores[0].metrics["accuracy"].value == 0.5


@pytest.mark.anyio
async def test_edit_score_with_provenance():
    """Test editing scores with provenance tracking."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    sample = log.samples[0]
    original_value = sample.scores["single_metric_scorer"].value

    provenance = ProvenanceData(author="test_editor", reason="Quality improvement")
    edit = ScoreEdit(value=5, provenance=provenance)
    edit_score(log, sample.id, "single_metric_scorer", edit)

    # Check the score was edited
    updated_score = sample.scores["single_metric_scorer"]
    assert updated_score.value == 5
    assert updated_score.history[0].value == original_value
    assert len(updated_score.history) == 2
    assert updated_score.history[1].provenance.author == "test_editor"


@pytest.mark.anyio
async def test_edit_score_error_cases():
    """Test error handling in edit_score function."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    edit = ScoreEdit(value=5)

    with pytest.raises(ValueError, match="Sample with id invalid_id not found"):
        edit_score(log, "invalid_id", "single_metric_scorer", edit)


@pytest.mark.anyio
async def test_edit_score_without_recompute():
    """Test that edits don't auto-recompute when disabled."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    original_mean = log.results.scores[0].metrics["mean"].value

    edit = ScoreEdit(value=100)
    edit_score(
        log,
        log.samples[0].id,
        "single_metric_scorer",
        edit,
        recompute_metrics=False,
    )

    assert log.results.scores[0].metrics["mean"].value == original_mean

    recompute_metrics(log)
    assert log.results.scores[0].metrics["mean"].value != original_mean


@pytest.mark.anyio
async def test_edit_score_multiple_epochs_with_epoch_specified():
    """Test editing scores when there are multiple epochs and epoch is specified."""
    logs = await eval_async(single_metric_task(), epochs=3)
    log = logs[0]

    sample_id = log.samples[0].id

    edit = ScoreEdit(value=5)
    edit_score(
        log, sample_id, "single_metric_scorer", edit, recompute_metrics=False, epoch=1
    )

    for sample in log.samples:
        if sample.id == sample_id:
            expected = 5 if sample.epoch == 1 else 1
            assert sample.scores["single_metric_scorer"].value == expected


@pytest.mark.anyio
async def test_edit_score_multiple_epochs_without_epoch_fails():
    """Test that editing without specifying epoch fails when there are multiple epochs."""
    logs = await eval_async(single_metric_task(), epochs=2)
    log = logs[0]

    sample_id = log.samples[0].id

    edit = ScoreEdit(value=5)

    with pytest.raises(
        ValueError,
        match=r"Multiple samples found with id .+\. You must specify the epoch parameter\.",
    ):
        edit_score(log, sample_id, "single_metric_scorer", edit)


@pytest.mark.anyio
async def test_edit_score_invalid_epoch():
    """Test that editing with an invalid epoch raises an error."""
    logs = await eval_async(single_metric_task(), epochs=2)
    log = logs[0]

    sample_id = log.samples[0].id

    edit = ScoreEdit(value=5)

    with pytest.raises(ValueError, match=r"Sample with id .+ and epoch 5 not found"):
        edit_score(log, sample_id, "single_metric_scorer", edit, epoch=5)


@pytest.mark.anyio
async def test_add_new_score():
    """Test adding a completely new score to a sample."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]

    assert "new_custom_score" not in sample.scores

    edit = ScoreEdit(value=0.75, explanation="Manually added score")
    edit_score(log, sample.id, "new_custom_score", edit, recompute_metrics=False)

    assert "new_custom_score" in sample.scores
    new_score = sample.scores["new_custom_score"]
    assert new_score.value == 0.75
    assert new_score.explanation == "Manually added score"
    assert new_score.answer is None
    assert len(new_score.history) == 1
    assert new_score.history[0].value == 0.75


@pytest.mark.anyio
async def test_add_new_score_without_value_fails():
    """Test that adding a new score without a value raises an error."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]

    edit = ScoreEdit(explanation="No value provided")

    with pytest.raises(
        ValueError, match="Cannot add new score .* without providing a value"
    ):
        edit_score(log, sample.id, "new_score", edit)


@pytest.mark.anyio
async def test_add_score_when_scores_is_none():
    """Test adding a score when sample.scores is None."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]
    sample.scores = None

    edit = ScoreEdit(value=1.0)
    edit_score(log, sample.id, "new_score", edit, recompute_metrics=False)

    assert sample.scores is not None
    assert "new_score" in sample.scores
    assert sample.scores["new_score"].value == 1.0


@pytest.mark.anyio
async def test_add_new_score_with_provenance():
    """Test adding a new score with provenance tracking."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]

    provenance = ProvenanceData(author="annotator", reason="Manual annotation")
    edit = ScoreEdit(value="C", provenance=provenance)
    edit_score(log, sample.id, "annotation_score", edit, recompute_metrics=False)

    new_score = sample.scores["annotation_score"]
    assert new_score.value == "C"
    assert len(new_score.history) == 1
    assert new_score.history[0].provenance.author == "annotator"


@pytest.mark.anyio
async def test_add_new_score_creates_event():
    """Test that adding a new score creates a ScoreEditEvent."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]

    edit = ScoreEdit(value=0.5)
    edit_score(log, sample.id, "new_score", edit, recompute_metrics=False)

    score_edit_events = [e for e in sample.events if isinstance(e, ScoreEditEvent)]
    new_event = next(
        (e for e in score_edit_events if e.score_name == "new_score"), None
    )

    assert new_event is not None
    assert new_event.edit.value == 0.5


@pytest.mark.anyio
async def test_edit_after_add_maintains_history():
    """Test that editing a newly added score maintains correct history."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]

    edit1 = ScoreEdit(value=0.5, explanation="Initial")
    edit_score(log, sample.id, "new_score", edit1, recompute_metrics=False)

    edit2 = ScoreEdit(value=0.75, explanation="Updated")
    edit_score(log, sample.id, "new_score", edit2, recompute_metrics=False)

    score = sample.scores["new_score"]
    assert score.value == 0.75
    assert score.explanation == "Updated"
    assert len(score.history) == 2
    assert score.history[0].value == 0.5
    assert score.history[1].value == 0.75


@pytest.mark.anyio
async def test_add_new_score_with_recompute_metrics():
    """Test adding new score with recompute_metrics=True doesn't break existing metrics."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    original_mean = log.results.scores[0].metrics["mean"].value
    assert original_mean == 1.0

    sample = log.samples[0]
    edit = ScoreEdit(value=0.75)
    edit_score(log, sample.id, "new_custom_score", edit)

    assert "new_custom_score" in sample.scores
    assert sample.scores["new_custom_score"].value == 0.75
    assert log.results.scores[0].metrics["mean"].value == original_mean


@solver
def solver_writes_score() -> Solver:
    async def run(state: TaskState, generate: Generate) -> TaskState:
        state.scores = {} if state.scores is None else state.scores
        state.scores["custom_key"] = Score(value=1.0)
        return state

    return run


@task
def task_with_metrics_no_scorer():
    return Task(
        dataset=MemoryDataset([Sample(input="") for _ in range(4)]),
        solver=solver_writes_score(),
        metrics=[mean()],
    )


@pytest.mark.anyio
async def test_recompute_metrics_when_task_has_no_scorers():
    """recompute_metrics handles task metrics when log.eval.scorers is None."""
    logs = await eval_async(task_with_metrics_no_scorer(), model="mockllm/model")
    log = logs[0]

    assert log.eval.scorers is None
    assert log.results.scores[0].name == "custom_key"
    assert log.results.scores[0].metrics["mean"].value == 1.0

    edit_score(log, log.samples[0].id, "custom_key", ScoreEdit(value=0.0))

    assert log.results.scores[0].name == "custom_key"
    assert log.results.scores[0].metrics["mean"].value == 0.75  # (0 + 1 + 1 + 1) / 4


@solver
def solver_relabels_category(set_score: bool = False) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state.metadata["category"] = "relabelled"
        if set_score:
            state.scores = {"solver_score": _score_for_sample_one(state)}
        return state

    return solve


def _score_for_sample_one(state: TaskState) -> Score:
    return Score(value="C" if state.sample_id == 1 else "I")


@scorer(metrics=[grouped(accuracy(), "category"), stderr(cluster="category")])
def correct_for_sample_one() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return _score_for_sample_one(state)

    return score


def _category_task(**kwargs: Any) -> Task:
    return Task(
        dataset=MemoryDataset(
            [
                Sample(id=1, input="a", metadata={"category": "x"}),
                Sample(id=2, input="b", metadata={"category": "y"}),
            ]
        ),
        **kwargs,
    )


def _metric_values(log: EvalLog, index: int = 0) -> dict[str, float]:
    assert log.results is not None
    return {k: v.value for k, v in log.results.scores[index].metrics.items()}


# grouped by the solver's category; the clustered stderr has one cluster
FINAL_CATEGORY_METRICS = {"relabelled": 0.5, "all": 0.5, "stderr": 0.0}


@pytest.mark.anyio
async def test_recomputed_metrics_match_the_run_when_a_solver_changes_metadata():
    """The run's metrics and recomputed ones group by the final metadata."""
    task = _category_task(
        solver=solver_relabels_category(), scorer=correct_for_sample_one()
    )
    log = (await eval_async(task, model="mockllm/model"))[0]
    assert _metric_values(log) == FINAL_CATEGORY_METRICS

    recompute_metrics(log)
    assert _metric_values(log) == FINAL_CATEGORY_METRICS

    # a score edit that changes no value leaves the metrics as they were
    edit_score(log, 1, "correct_for_sample_one", ScoreEdit(explanation="clarified"))
    assert _metric_values(log) == FINAL_CATEGORY_METRICS


@pytest.mark.anyio
async def test_posthoc_scores_match_the_run_when_a_solver_changes_metadata():
    """score_async() reports the run's metrics, also for a key only the log has."""
    task = _category_task(
        solver=solver_relabels_category(), scorer=correct_for_sample_one()
    )
    log = (await eval_async(task, model="mockllm/model"))[0]
    assert _metric_values(log) == FINAL_CATEGORY_METRICS
    assert log.samples is not None
    for sample in log.samples:
        sample.metadata["tool_used"] = sample.id == 1

    @scorer(metrics=[grouped(accuracy(), "tool_used")])
    def tool_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return _score_for_sample_one(state)

        return score

    rescored = await score_async(log, [correct_for_sample_one()], action="overwrite")
    assert _metric_values(rescored) == FINAL_CATEGORY_METRICS
    recompute_metrics(rescored)
    assert _metric_values(rescored) == FINAL_CATEGORY_METRICS

    appended = await score_async(rescored, [tool_scorer()], action="append")
    tool_metrics = {"True": 1.0, "False": 0.0, "all": 0.5}
    assert _metric_values(appended, -1) == tool_metrics
    recompute_metrics(appended)
    assert _metric_values(appended, -1) == tool_metrics


@pytest.mark.anyio
async def test_recomputed_metrics_of_solver_set_scores_use_final_metadata():
    """A solver-set score's metrics get the final metadata, in the run and on recompute."""
    task = _category_task(
        solver=solver_relabels_category(set_score=True),
        metrics=[grouped(accuracy(), "category")],
    )
    log = (await eval_async(task, model="mockllm/model"))[0]
    expected = {"relabelled": 0.5, "all": 0.5}
    assert _metric_values(log) == expected

    recompute_metrics(log)
    assert _metric_values(log) == expected


@solver
def solver_adds_bucket() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state.metadata["bucket"] = "odd" if int(state.sample_id) % 2 else "even"
        return state

    return solve


@scorer(metrics=[grouped(accuracy(), "bucket")])
def correct_for_odd_ids() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value="C" if int(state.sample_id) % 2 else "I")

    return score


@pytest.mark.anyio
async def test_run_grouped_by_a_key_a_solver_adds_completes():
    """Metrics grouped by a key only the solver sets see it in a fresh run."""
    task = Task(
        dataset=MemoryDataset([Sample(id=1, input="a"), Sample(id=2, input="b")]),
        solver=solver_adds_bucket(),
        scorer=correct_for_odd_ids(),
    )
    log = (await eval_async(task, model="mockllm/model"))[0]
    assert log.status == "success"
    assert _metric_values(log) == {"odd": 1.0, "even": 0.0, "all": 0.5}

    recompute_metrics(log)
    assert _metric_values(log) == {"odd": 1.0, "even": 0.0, "all": 0.5}


def test_resolve_scorers_info_loads_task_file_metrics_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Trusted recompute imports the task file once for its custom scorer metrics."""
    import inspect_ai._eval.score as score_module
    from inspect_ai._eval.loader import load_file_tasks as real_load_file_tasks
    from inspect_ai._util.registry import _registry, registry_key
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalLog,
        EvalMetricDefinition,
        EvalScorer,
        EvalSpec,
    )

    metric_one = "task_file_recompute_metric_one"
    metric_two = "task_file_recompute_metric_two"
    task_file = tmp_path / "custom_metric_task.py"
    task_file.write_text(
        f"""
from inspect_ai import Task, task
from inspect_ai.dataset import MemoryDataset
from inspect_ai.scorer import Metric, SampleScore, metric


@metric
def {metric_one}() -> Metric:
    def score(scores: list[SampleScore]) -> float:
        return 0.25

    return score


@metric
def {metric_two}() -> Metric:
    def score(scores: list[SampleScore]) -> float:
        return 0.5

    return score


@task
def custom_metric_task():
    return Task(dataset=MemoryDataset([]), plan=[])
""",
        encoding="utf-8",
    )

    for metric_name in (metric_one, metric_two):
        _registry.pop(registry_key("metric", metric_name), None)

    load_calls: list[Path] = []

    def load_file_tasks_once(path: Path) -> None:
        load_calls.append(path)
        real_load_file_tasks(path)

    monkeypatch.setattr(score_module, "load_file_tasks", load_file_tasks_once)

    log = EvalLog(
        eval=EvalSpec(
            created="2026-05-21T00:00:00+00:00",
            task="custom_metric_task",
            task_file=task_file.as_posix(),
            dataset=EvalDataset(samples=0),
            model="mockllm/model",
            config=EvalConfig(),
            scorers=[
                EvalScorer(
                    name="custom_scorer",
                    metrics=[
                        EvalMetricDefinition(name=metric_one),
                        {"group": [EvalMetricDefinition(name=metric_two)]},
                    ],
                )
            ],
        )
    )

    # untrusted (the default) never imports the task file
    with pytest.raises(LookupError, match=metric_one):
        score_module.resolve_scorers_info(log)
    assert load_calls == []

    infos = score_module.resolve_scorers_info(
        log, task_import=score_module.LogTaskFileImport(log, trust_log=True)
    )

    assert load_calls == [task_file.absolute()]
    metrics = infos[0].metrics
    assert isinstance(metrics, list)
    first_metric = metrics[0]
    assert not isinstance(first_metric, dict)
    assert first_metric([]) == 0.25
    grouped_metrics = metrics[1]
    assert isinstance(grouped_metrics, dict)
    assert grouped_metrics["group"][0]([]) == 0.5


@pytest.mark.anyio
async def test_recompute_preserves_results_metadata():
    """recompute_metrics should preserve caller-set EvalResults.metadata across the recompute."""
    logs = await eval_async(single_metric_task())
    log = logs[0]

    log.results.metadata = {"training_step": 1234, "run_tag": "exp-42"}

    edit_score(
        log,
        log.samples[0].id,
        "single_metric_scorer",
        ScoreEdit(value=0),
        recompute_metrics=False,
    )
    recompute_metrics(log)
    assert log.results.metadata == {"training_step": 1234, "run_tag": "exp-42"}


@pytest.mark.anyio
async def test_recompute_preserves_logged_samples():
    """recompute_metrics must carry EvalResults.logged_samples across the rebuild.

    The eval-set run-vs-reuse check classifies a drained log by this count;
    a rebuild that dropped it would make the log read complete and the
    abandoned remainder would silently never re-run.
    """
    logs = await eval_async(single_metric_task())
    log = logs[0]
    assert log.results.logged_samples is None

    log.results.logged_samples = 0

    edit_score(
        log,
        log.samples[0].id,
        "single_metric_scorer",
        ScoreEdit(value=0),
        recompute_metrics=False,
    )
    recompute_metrics(log)
    assert log.results.logged_samples == 0


@pytest.mark.anyio
async def test_edit_preserves_reason_by_default():
    """An edit that doesn't mention reason leaves it unchanged (UNCHANGED default)."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]
    sample.scores["single_metric_scorer"].reason = "invalid_response_format"

    edit_score(
        log,
        sample.id,
        "single_metric_scorer",
        ScoreEdit(value=0),
        recompute_metrics=False,
    )

    assert sample.scores["single_metric_scorer"].reason == "invalid_response_format"


@pytest.mark.anyio
async def test_edit_sets_and_clears_reason():
    """An edit can set reason to a new value or clear it with explicit None."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]
    sample.scores["single_metric_scorer"].reason = "invalid_response_format"

    edit_score(
        log,
        sample.id,
        "single_metric_scorer",
        ScoreEdit(value=0, reason=None),
        recompute_metrics=False,
    )
    assert sample.scores["single_metric_scorer"].reason is None

    edit_score(
        log,
        sample.id,
        "single_metric_scorer",
        ScoreEdit(reason="refusal"),
        recompute_metrics=False,
    )
    assert sample.scores["single_metric_scorer"].reason == "refusal"


@pytest.mark.anyio
async def test_edit_history_captures_original_reason():
    """The synthesized original-state history entry records the pre-edit reason."""
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]
    sample.scores["single_metric_scorer"].reason = "grader_failed"

    edit_score(
        log,
        sample.id,
        "single_metric_scorer",
        ScoreEdit(value=0, reason=None),
        recompute_metrics=False,
    )

    original = sample.scores["single_metric_scorer"].history[0]
    assert original.reason == "grader_failed"


@pytest.mark.anyio
async def test_edit_clearing_reason_drops_legacy_unscored_reason_metadata():
    """Explicitly clearing `reason` must also drop legacy `metadata["unscored_reason"]`.

    Logs written before `reason` existed (#4048) record the grade-parse
    failure mode in `metadata["unscored_reason"]`; `Score`'s before-validator
    lifts that into `reason` for scores that don't already set it. If a user
    then edits such a score to explicitly clear `reason`, the persisted JSON
    (written with `exclude_none=True`) omits the `reason` key entirely -
    indistinguishable from "never set". Without also dropping the legacy
    metadata key, re-validating that JSON (as happens on log read) would
    resurrect the cleared reason.
    """
    logs = await eval_async(single_metric_task())
    log = logs[0]
    sample = log.samples[0]

    legacy_score = Score(value=0, metadata={"unscored_reason": "grade_parse_failure"})
    assert legacy_score.reason == "grade_parse_failure"
    sample.scores["single_metric_scorer"] = legacy_score

    edit_score(
        log,
        sample.id,
        "single_metric_scorer",
        ScoreEdit(reason=None),
        recompute_metrics=False,
    )

    edited_score = sample.scores["single_metric_scorer"]
    assert edited_score.reason is None
    assert edited_score.metadata is not None
    assert "unscored_reason" not in edited_score.metadata

    # Simulate a log write (exclude_none=True) followed by a read
    # (Score.model_validate) - the cleared reason must not be resurrected.
    round_tripped = Score.model_validate(edited_score.model_dump(exclude_none=True))
    assert round_tripped.reason is None


@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.anyio
async def test_score_edit_none_fields_round_trip(
    tmp_path: Path, log_format: str
) -> None:
    """Answers and explanations an edit sets to None read back as None.

    ``reason`` is excluded; see test_legacy_score_edit_without_reason_keeps_reason.
    """
    log = (await eval_async(single_metric_task(), model="mockllm/model"))[0]
    assert log.samples
    sample_id = log.samples[0].id
    provenance = ProvenanceData(author="test_editor")
    edit_score(
        log,
        sample_id,
        "single_metric_scorer",
        ScoreEdit(value=0, explanation="why", provenance=provenance),
    )
    edit_score(
        log,
        sample_id,
        "single_metric_scorer",
        ScoreEdit(explanation=None, provenance=provenance),
    )
    assert log.samples[0].scores
    edited_history = log.samples[0].scores["single_metric_scorer"].history
    log_file = (tmp_path / f"log.{log_format}").as_posix()
    await write_eval_log_async(log, log_file)

    read_sample = await read_eval_log_sample_async(log_file, id=sample_id, epoch=1)

    assert read_sample.scores
    history = read_sample.scores["single_metric_scorer"].history
    assert history[0].answer is None
    assert history[0].explanation is None
    assert history[2].explanation is None
    assert history[2].answer == "UNCHANGED"

    def fields(edits: list[ScoreEdit]) -> list[tuple[Any, ...]]:
        return [(e.value, e.answer, e.explanation, e.metadata) for e in edits]

    assert fields(history) == fields(edited_history)
    edit_events = [e for e in read_sample.events if isinstance(e, ScoreEditEvent)]
    assert fields([e.edit for e in edit_events]) == fields(history[1:])


def _score_edit_with_none(field: str) -> ScoreEdit:
    values: dict[str, Any] = {"value": "C", field: None}
    return ScoreEdit(**values)


def _dump_score_edit_selection(
    edit: ScoreEdit,
    selection: Literal["include", "exclude"],
    selected: Any,
) -> dict[str, Any]:
    kwargs = {selection: selected}
    dumped = edit.model_dump(mode="json", exclude_none=True, **kwargs)
    return dumped


@pytest.mark.parametrize("field", ["answer", "explanation", "reason"])
def test_score_edit_explicit_none_fields_serialize_as_null(field: str) -> None:
    edit = _score_edit_with_none(field)

    dumped = edit.model_dump(mode="json", exclude_none=True)

    assert field in dumped
    assert dumped[field] is None


@pytest.mark.parametrize("field", ["answer", "explanation", "reason"])
@pytest.mark.parametrize("serializer", ["model_dump", "model_dump_json"])
@pytest.mark.parametrize("selection", ["exclude", "include"])
def test_score_edit_none_fields_respect_field_selection(
    field: str,
    serializer: str,
    selection: str,
) -> None:
    edit = _score_edit_with_none(field)
    kwargs: dict[str, Any] = (
        {"exclude": {field}} if selection == "exclude" else {"include": {"value"}}
    )

    if serializer == "model_dump":
        dumped = edit.model_dump(mode="json", exclude_none=True, **kwargs)
    else:
        dumped = json.loads(edit.model_dump_json(exclude_none=True, **kwargs))

    assert field not in dumped


@pytest.mark.parametrize("field", ["answer", "explanation", "reason"])
@pytest.mark.parametrize(
    ("selection", "selected", "expected_present"),
    [
        ("exclude", False, True),
        ("exclude", True, False),
        ("include", False, True),
        ("include", True, True),
    ],
)
def test_score_edit_none_fields_respect_mapping_selection(
    field: str,
    selection: Literal["include", "exclude"],
    selected: bool,
    expected_present: bool,
) -> None:
    edit = _score_edit_with_none(field)
    selected_fields = (
        {"value": True, field: selected}
        if selection == "include"
        else {field: selected}
    )
    dumped = _dump_score_edit_selection(edit, selection, selected_fields)

    assert (field in dumped) is expected_present


@pytest.mark.parametrize("field", ["answer", "explanation", "reason"])
@pytest.mark.parametrize(
    ("selection", "selection_value", "expected_present"),
    [
        ("include", {"__all__": True}, True),
        ("include", {"__all__": False}, True),
        ("include", {"__all__"}, True),
        ("exclude", {"__all__": True}, False),
        ("exclude", {"__all__": False}, True),
        ("exclude", {"__all__"}, False),
    ],
)
def test_score_edit_none_fields_respect_all_selection(
    field: str,
    selection: Literal["include", "exclude"],
    selection_value: Any,
    expected_present: bool,
) -> None:
    edit = _score_edit_with_none(field)
    dumped = _dump_score_edit_selection(edit, selection, selection_value)

    assert (field in dumped) is expected_present


@pytest.mark.parametrize("field", ["answer", "explanation", "reason"])
@pytest.mark.parametrize(
    ("selection", "selection_kind", "expected_present"),
    [
        ("include", "field", True),
        ("include", "field_all", True),
        ("exclude", "field_all", True),
        ("exclude", "all_field", True),
        ("exclude", "all_true_field_false", True),
        ("exclude", "all_true_field_all", True),
        ("exclude", "all_true_field_ellipsis", False),
    ],
)
def test_score_edit_none_fields_respect_scalar_mapping_selection(
    field: str,
    selection: Literal["include", "exclude"],
    selection_kind: str,
    expected_present: bool,
) -> None:
    edit = _score_edit_with_none(field)
    selection_cases: dict[str, dict[str, Any]] = {
        "field": {field: False},
        "field_all": {field: {"__all__": True}},
        "all_field": {"__all__": {field: True}},
        "all_true_field_false": {"__all__": True, field: False},
        "all_true_field_all": {"__all__": True, field: {"__all__": True}},
        "all_true_field_ellipsis": {"__all__": True, field: ...},
    }
    selected = selection_cases[selection_kind]

    dumped = _dump_score_edit_selection(edit, selection, selected)

    assert (field in dumped) is expected_present


@pytest.mark.parametrize(
    ("kwargs", "expected_present"),
    [
        (
            {"include": {"history": {0: {"reason": True}}}},
            True,
        ),
        (
            {"include": {"history": {"__all__": {"reason": True}}}},
            True,
        ),
        (
            {"exclude": {"history": {0: {"reason": True}}}},
            False,
        ),
        (
            {"exclude": {"history": {"__all__": {"reason": True}}}},
            False,
        ),
        (
            {"exclude": {"history": {0: {"__all__": True, "reason": False}}}},
            True,
        ),
    ],
)
def test_score_edit_none_reason_respects_nested_selection(
    kwargs: dict[str, Any],
    expected_present: bool,
) -> None:
    score = Score(
        value="C",
        history=[ScoreEdit(value="C", reason=None)],
    )

    dumped = score.model_dump(mode="json", exclude_none=True, **kwargs)
    edit = dumped["history"][0]

    assert ("reason" in edit) is expected_present


def test_score_edit_none_reason_respects_nested_all_set() -> None:
    score = Score(
        value="C",
        history=[ScoreEdit(value="C", reason=None)],
    )

    dumped = score.model_dump(
        mode="json",
        exclude_none=True,
        exclude={"history": {"__all__"}},
    )

    assert dumped["history"] == []


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_score_edit_json_schema_keeps_typed_fields(
    mode: Literal["validation", "serialization"],
) -> None:
    schema = ScoreEdit.model_json_schema(mode=mode)

    assert set(schema["properties"]) == {
        "value",
        "answer",
        "explanation",
        "reason",
        "metadata",
        "provenance",
    }
    assert "#/$defs/ScoreEdit" not in json.dumps(schema)


def test_score_edit_default_reason_serializes_as_unchanged() -> None:
    edit = ScoreEdit(value="C")

    dumped = edit.model_dump(mode="json", exclude_none=True)

    assert dumped["reason"] == "UNCHANGED"


@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.anyio
async def test_score_edit_explicit_none_reason_round_trip(
    tmp_path: Path, log_format: str
) -> None:
    log = (await eval_async(single_metric_task(), model="mockllm/model"))[0]
    assert log.samples
    sample = log.samples[0]
    sample_id = sample.id
    assert sample.scores

    sample.scores["single_metric_scorer"] = Score(
        value=0,
        reason="grader_failed",
    )

    edit_score(
        log,
        sample_id,
        "single_metric_scorer",
        ScoreEdit(
            value=1,
            reason=None,
            provenance=ProvenanceData(author="test_editor"),
        ),
    )

    log_file = (tmp_path / f"score-edit-reason.{log_format}").as_posix()
    await write_eval_log_async(log, log_file)

    restored = await read_eval_log_sample_async(log_file, id=sample_id, epoch=1)
    assert restored.scores
    restored_score = restored.scores["single_metric_scorer"]

    assert restored_score.reason is None
    assert restored_score.history[0].reason == "grader_failed"
    assert restored_score.history[-1].reason is None

    edit_events = [e for e in restored.events if isinstance(e, ScoreEditEvent)]
    assert edit_events
    assert edit_events[-1].edit.reason is None


def test_score_edit_missing_fields_are_unchanged_outside_log_reads() -> None:
    assert ScoreEdit.model_validate({"value": 1}).answer == "UNCHANGED"
    assert ScoreEdit(value=1).reason == "UNCHANGED"
    edit = ScoreEdit.model_validate({"value": 1}, context={"events_by_uuid": {}})
    assert edit.explanation == "UNCHANGED"


@pytest.mark.anyio
async def test_legacy_score_edit_without_reason_keeps_reason() -> None:
    """Edits written before ScoreEdit.reason existed have no reason key.

    A missing reason can't be told apart from a None that exclude_none
    dropped, so it keeps meaning UNCHANGED. Re-applying such an edit must not
    clear the score's reason.
    """
    legacy_edit = ScoreEdit.model_validate(
        {
            "value": 0,
            "answer": "UNCHANGED",
            "explanation": "UNCHANGED",
            "metadata": "UNCHANGED",
        },
        context=get_deserializing_context(),
    )
    assert legacy_edit.reason == "UNCHANGED"

    log = (await eval_async(single_metric_task(), model="mockllm/model"))[0]
    assert log.samples
    sample = log.samples[0]
    scores = sample.scores
    assert scores is not None
    scores["single_metric_scorer"] = Score(
        value=1, metadata={"unscored_reason": "grade_parse_failure"}
    )
    edit_score(
        log, sample.id, "single_metric_scorer", legacy_edit, recompute_metrics=False
    )

    edited = scores["single_metric_scorer"]
    assert edited.reason == "grade_parse_failure"
    assert edited.metadata == {"unscored_reason": "grade_parse_failure"}


# exclude_samples


def _provenance(reason: str = "environment was broken") -> ProvenanceData:
    return ProvenanceData(author="operator", reason=reason)


@scorer(metrics=[accuracy()])
def metadata_value_scorer() -> Scorer:
    """Scores `C` or `I` from the sample's `values` metadata, one per epoch."""

    async def score(state: TaskState, target: Target):
        return Score(
            value=state.metadata["values"][state.epoch - 1],
            answer=f"answer {state.sample_id}",
            metadata={"epoch": state.epoch},
        )

    return score


@solver
def fail_on_sample(sample_id: str) -> Solver:
    async def run(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == sample_id:
            raise RuntimeError("sample failed")
        return state

    return run


@solver
def write_solver_key() -> Solver:
    async def run(state: TaskState, generate: Generate) -> TaskState:
        state.scores = {} if state.scores is None else state.scores
        state.scores["solver_key"] = Score(value=1.0)
        return state

    return run


def _value_task(values: dict[str, list[str]], **kwargs: Any) -> Task:
    return Task(
        dataset=MemoryDataset(
            [
                Sample(id=id, input="", metadata={"values": v})
                for id, v in values.items()
            ]
        ),
        scorer=kwargs.pop("scorer", metadata_value_scorer()),
        **kwargs,
    )


@pytest.mark.anyio
async def test_exclude_samples_edits_every_key():
    """Deduplicated, appended and solver-written keys are all excluded."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [Sample(id="a", input="", target="x"), Sample(id="b", input="")]
                ),
                solver=write_solver_key(),
                scorer=[match(), includes(), match()],
            ),
            model="mockllm/model",
        )
    )[0]
    log = await score_async(log, [exact()], action="append")
    sample = log.samples[0]
    assert sorted(sample.scores) == [
        "exact",
        "includes",
        "match",
        "match1",
        "solver_key",
    ]
    sample.scores["includes"].metadata = {"unscored_reason": "legacy", "k": 1}
    originals = {name: s.model_copy(deep=True) for name, s in sample.scores.items()}
    other_scores = log.samples[1].model_dump_json(include={"scores"})

    provenance = _provenance()
    exclude_samples(log, ["a"], provenance)

    for name, original in originals.items():
        edited = sample.scores[name]
        assert score_is_excluded(edited), name
        assert edited.explanation == "environment was broken"
        assert edited.answer == original.answer
        assert edited.history[0].value == original.value
        assert edited.history[-1].provenance == provenance
    assert sample.scores["includes"].metadata == {"k": 1}
    assert sample.scores["includes"].history[0].metadata == {
        "unscored_reason": "legacy",
        "k": 1,
    }
    assert sample.scores["match"].metadata == originals["match"].metadata
    assert sum(isinstance(e, ScoreEditEvent) for e in sample.events) == len(originals)
    assert log.samples[1].model_dump_json(include={"scores"}) == other_scores
    match_score = next(s for s in log.results.scores if s.name == "match")
    assert match_score.unscored_samples == 1


@pytest.mark.anyio
async def test_exclude_samples_errored_sample_without_scores():
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [Sample(id="a", input=""), Sample(id="b", input="")]
                ),
                solver=fail_on_sample("b"),
                scorer=[match(), includes()],
            ),
            model="mockllm/model",
            fail_on_error=False,
        )
    )[0]
    errored = log.samples[1]
    assert errored.error is not None and not errored.scores

    exclude_samples(log, ["b"], _provenance())

    assert list(errored.scores) == ["match"]
    assert score_is_excluded(errored.scores["match"])
    assert errored.error is not None


@scorer(metrics=[accuracy()])
def scores_all_but(sample_id: str) -> Scorer:
    """Scores `C`, and nothing for `sample_id`."""

    async def score(state: TaskState, target: Target) -> Score | None:
        return None if state.sample_id == sample_id else Score(value="C")

    return score


@pytest.mark.anyio
async def test_exclude_samples_sample_without_scores_uses_recorded_score_name():
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [Sample(id="a", input=""), Sample(id="b", input="")]
                ),
                scorer=scores_all_but("b"),
            ),
            model="mockllm/model",
        )
    )[0]
    log = await score_async(
        log, {"strict": scores_all_but("b")}, action="overwrite", display="none"
    )
    unscored = log.samples[1]
    assert not unscored.scores

    exclude_samples(log, ["b"], _provenance())

    assert list(unscored.scores) == ["strict"]
    assert score_is_excluded(unscored.scores["strict"])
    assert [e.score_name for e in unscored.events if isinstance(e, ScoreEditEvent)] == [
        "strict"
    ]
    assert [score.name for score in log.results.scores] == ["strict"]


@pytest.mark.anyio
async def test_exclude_samples_refuses_sample_without_scores_or_scorers():
    log = (
        await eval_async(
            Task(dataset=MemoryDataset([Sample(id="a", input="")])),
            model="mockllm/model",
        )
    )[0]
    assert log.eval.scorers is None and not log.samples[0].scores
    before = log.model_dump_json()

    with pytest.raises(ValueError, match="names no scorer"):
        exclude_samples(log, ["a"], _provenance())
    assert log.model_dump_json() == before


@pytest.mark.anyio
async def test_exclude_samples_selectors():
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [
                        Sample(input="", metadata={"values": ["C", "C"]})
                        for _ in range(3)
                    ]
                ),
                scorer=metadata_value_scorer(),
                epochs=Epochs(2),
            ),
            model="mockllm/model",
        )
    )[0]
    assert {s.id for s in log.samples} == {1, 2, 3}
    before = log.model_dump_json()

    # unmatched selectors are all named and nothing is edited
    with pytest.raises(ValueError, match=r"'zz', \(1, 5\)"):
        exclude_samples(log, [1, "zz", (1, 5)], _provenance())
    assert log.model_dump_json() == before
    with pytest.raises(ValueError, match="not an id or an"):
        exclude_samples(log, [cast(Any, (1,))], _provenance())

    # a bare id covers every epoch, a string matches an int id, a pair one epoch
    exclude_samples(log, [1, "2", (3, 2), (1, 1)], _provenance())
    excluded = {
        (s.id, s.epoch)
        for s in log.samples
        if score_is_excluded(s.scores["metadata_value_scorer"])
    }
    assert excluded == {(1, 1), (1, 2), (2, 1), (2, 2), (3, 2)}


@pytest.mark.anyio
async def test_exclude_samples_reapplied():
    """Excluding an excluded sample again records another edit."""
    log = (
        await eval_async(_value_task({"a": ["C"], "b": ["C"]}), model="mockllm/model")
    )[0]
    exclude_samples(log, ["a"], _provenance())
    sample = log.samples[0]
    score = sample.scores["metadata_value_scorer"]
    history = len(score.history)
    events = sum(isinstance(e, ScoreEditEvent) for e in sample.events)

    exclude_samples(log, ["a", "b"], _provenance("again"))
    assert len(score.history) == history + 1
    assert sum(isinstance(e, ScoreEditEvent) for e in sample.events) == events + 1
    provenance = score.history[-1].provenance
    assert provenance is not None and provenance.reason == "again"
    assert score_is_excluded(score)
    assert score_is_excluded(log.samples[1].scores["metadata_value_scorer"])

    # a later edit of the value means the score is no longer excluded
    edit_score(log, "a", "metadata_value_scorer", ScoreEdit(value=1))
    exclude_samples(log, ["a"], _provenance())
    assert score_is_excluded(score)


@pytest.mark.anyio
async def test_exclude_samples_empty_selectors_resolve_metrics():
    """No selector edits nothing, but an unbuildable metric is still refused."""
    log = (await eval_async(_value_task({"a": ["C"]}), model="mockllm/model"))[0]
    log.eval.scorers[0].metrics = [EvalMetricDefinition(name="no_such_metric")]
    before = log.model_dump_json()

    with pytest.raises(LookupError, match="no_such_metric"):
        exclude_samples(log, [], _provenance())
    assert log.model_dump_json() == before


@pytest.mark.anyio
async def test_exclude_samples_recomputes_metrics():
    log = (
        await eval_async(
            _value_task({"a": ["C"], "b": ["I"], "c": ["C"], "d": ["C"]}),
            model="mockllm/model",
        )
    )[0]
    assert log.results.scores[0].metrics["accuracy"].value == 0.75

    exclude_samples(log, ["b"], _provenance())

    assert log.results.scores[0].metrics["accuracy"].value == 1.0
    assert log.results.scores[0].scored_samples == 3
    assert log.results.scores[0].unscored_samples == 1


@pytest.mark.anyio
async def test_exclude_samples_reduces_with_recorded_reducer():
    # an eval-level reducer recorded for a one-epoch task
    log = (
        await eval_async(
            _value_task({"a": ["C"] * 5, "b": ["I"] * 5}),
            model="mockllm/model",
            epochs=Epochs(5, "pass_at_5"),
        )
    )[0]
    assert log.eval.config.epochs_reducer == ["pass_at_5"]
    exclude_samples(log, [("a", 1)], _provenance())
    assert [s.reducer for s in log.results.scores] == ["pass_at_5"]

    # majority over C, C, I once epoch 1 is excluded (mean would give 2/3)
    log = (
        await eval_async(
            _value_task({"a": ["C", "C", "C", "I"]}, epochs=Epochs(4, "majority")),
            model="mockllm/model",
        )
    )[0]
    assert log.eval.config.epochs_reducer == ["majority"]
    exclude_samples(log, [("a", 1)], _provenance())
    assert log.results.scores[0].reducer == "majority"
    assert log.results.scores[0].metrics["accuracy"].value == 1.0


@pytest.mark.anyio
async def test_exclude_samples_refusals_leave_log_unchanged():
    log = (await eval_async(_value_task({"a": ["C"]}), model="mockllm/model"))[0]

    def refused(log: EvalLog, match: str, reason: str = "broken") -> None:
        before = log.model_dump_json()
        with pytest.raises((ValueError, LookupError), match=match):
            exclude_samples(log, ["a"], _provenance(reason))
        assert log.model_dump_json() == before

    refused(log.model_copy(update={"status": "started"}), "still being written")
    refused(log.model_copy(update={"samples": None}), "has no samples")
    refused(log, "reason is required", reason="")
    refused(log, "reason is required", reason="  ")

    missing_metric = log.model_copy(deep=True)
    missing_metric.eval.scorers[0].metrics = [
        EvalMetricDefinition(name="no_such_metric")
    ]
    refused(missing_metric, "no_such_metric.*import")

    missing_reducer = log.model_copy(deep=True)
    missing_reducer.eval.config.epochs_reducer = ["no_such_reducer"]
    refused(missing_reducer, "no_such_reducer.*import")


@scorer(metrics=[accuracy(to_float=value_to_float(correct="pass", incorrect="fail"))])
def pass_fail_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value=state.metadata["value"], explanation="original")

    return score


@scorer(metrics=[aggregate("verdict", mean(), to_float=value_to_float(correct="pass"))])
def pass_fail_key_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value={"verdict": state.metadata["value"]})

    return score


@pytest.mark.anyio
@pytest.mark.parametrize("trust_log", [False, True])
@pytest.mark.parametrize("scorer_fn", [pass_fail_scorer, pass_fail_key_scorer])
async def test_value_to_float_metric_option_survives_recompute(
    scorer_fn: Any, trust_log: bool, tmp_path: Path
):
    values = {"a": "pass", "b": "fail", "c": "pass", "d": "pass"}
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [
                        Sample(id=i, input="", metadata={"value": v})
                        for i, v in values.items()
                    ]
                ),
                scorer=scorer_fn(),
                epochs=Epochs(1, []),  # no reducer converting the values first
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def metric_value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert metric_value(log) == 0.75
    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    log = await read_eval_log_async(str(log_file))
    recompute_metrics(log, trust_log=trust_log)
    assert metric_value(log) == 0.75
    assert log.eval.scorers
    edit_score(log, "a", log.eval.scorers[0].name, ScoreEdit(explanation="checked"))
    assert metric_value(log) == 0.75
    exclude_samples(log, ["b"], _provenance())
    assert metric_value(log) == 1.0


def _recorded_arg(params: dict[str, Any]) -> dict[str, Any]:
    return {ARG_DECODER_KEY: VALUE_TO_FLOAT_DECODER, "params": params}


def test_value_to_float_metric_option_recorded_with_arguments():
    spec = as_metric_spec(accuracy(to_float=value_to_float(correct="pass")))
    assert spec.args["to_float"] == {
        ARG_DECODER_KEY: VALUE_TO_FLOAT_DECODER,
        "params": {
            "correct": "pass",
            "incorrect": "I",
            "partial": "P",
            "noanswer": "N",
        },
    }


def test_value_to_float_decoder_requires_exact_arguments():
    params = {"correct": "pass", "incorrect": "I", "partial": "P", "noanswer": "N"}
    with pytest.raises(ValueError, match="exactly"):
        registry_arg(_recorded_arg({k: v for k, v in params.items() if k != "correct"}))
    with pytest.raises(ValueError, match="exactly"):
        registry_arg(_recorded_arg({**params, "extra": "pass"}))
    assert registry_arg(_recorded_arg(params))("pass") == 1.0


def test_value_to_float_decoder_runs_under_untrusted_allowed_types():
    """The decoder is reached for an untrusted log, whose options may build only metrics."""
    converter = registry_arg(
        _recorded_arg(
            {"correct": "pass", "incorrect": "I", "partial": "P", "noanswer": "N"}
        ),
        allowed_types=frozenset({"metric"}),
    )

    assert converter("pass") == 1.0


def test_value_to_float_decoder_does_not_exempt_its_siblings():
    """A registry dict next to a converter is still checked against allowed_types."""
    with pytest.raises(DisallowedRegistryArg):
        registry_arg(
            {
                "to_float": _recorded_arg(
                    {
                        "correct": "pass",
                        "incorrect": "I",
                        "partial": "P",
                        "noanswer": "N",
                    }
                ),
                "nested": {"type": "solver", "name": "solver", "params": {}},
            },
            allowed_types=frozenset({"metric"}),
        )


def test_value_to_float_decoder_leaves_other_shapes_alone():
    """Only the exact recorded shape is decoded; ordinary dicts take the existing path."""
    assert registry_arg({"type": 1}) == {"type": 1}
    assert registry_arg({"type": "value_to_float", "params": {"correct": "pass"}}) == {
        "type": "value_to_float",
        "params": {"correct": "pass"},
    }
    assert registry_arg(
        {"type": "value_to_float_converter", "params": {"correct": "pass"}}
    ) == {
        "type": "value_to_float_converter",
        "params": {"correct": "pass"},
    }
    for malformed in (
        {ARG_DECODER_KEY: VALUE_TO_FLOAT_DECODER},
        {ARG_DECODER_KEY: VALUE_TO_FLOAT_DECODER, "params": []},
        {ARG_DECODER_KEY: VALUE_TO_FLOAT_DECODER, "params": {}, "extra": 1},
        {ARG_DECODER_KEY: "value_to_float_converter", "params": {}},
    ):
        assert registry_arg(malformed) == malformed


def test_value_to_float_arg_keys_match_recorded_params():
    spec = as_metric_spec(accuracy(to_float=value_to_float()))
    assert set(spec.args["to_float"]["params"]) == set(VALUE_TO_FLOAT_ARG_KEYS)


@pytest.mark.parametrize("type_name", ["value_to_float", "value_to_float_converter"])
def test_value_to_float_option_dict_is_not_read_as_a_converter(type_name: str):
    """A metric option of this shape is the caller's own data, not a recorded converter."""
    option = {"type": type_name, "params": {"correct": "pass"}}

    assert registry_arg(option) == option


@pytest.mark.parametrize(
    "sentinel",
    [
        pytest.param(("pass", "ok"), id="tuple"),
        pytest.param(["pass", "ok"], id="list"),
        pytest.param({"answers": ["pass", "ok"]}, id="nested-list"),
        pytest.param({"answers": {"verdict": "pass"}}, id="nested-dict"),
        pytest.param({"grade": "pass", "extra": float("nan")}, id="nan"),
        pytest.param({"grade": "pass", "extra": float("inf")}, id="inf"),
        pytest.param(None, id="null"),
        pytest.param(UserDict({"answers": "pass"}), id="userdict"),
    ],
)
def test_value_to_float_decoder_rejects_unreplayable_sentinels(sentinel: Any):
    """A saved log lists tuples, drops mapping subclasses and writes non-finite floats as null."""
    params = {"correct": "pass", "incorrect": "I", "partial": "P", "noanswer": "N"}
    with pytest.raises(ValueError, match="saved log"):
        registry_arg(_recorded_arg({**params, "correct": sentinel}))


def test_value_to_float_decoder_accepts_flat_dictionary_markers():
    """A flat dictionary of scalars, including null values, compares the same after a round trip."""
    marker = {"grade": "pass", "note": None}
    params = {
        "correct": marker,
        "incorrect": "I",
        "partial": "P",
        "noanswer": {"grade": "missing", "note": None},
    }

    converter = registry_arg(_recorded_arg(params))

    assert converter(dict(marker)) == 1.0


@scorer(metrics=[accuracy(to_float=value_to_float(correct=("pass", "ok")))])
def tuple_marker_tuple_score_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value=state.metadata["value"], explanation="original")

    return score


@scorer(metrics=[accuracy(to_float=value_to_float(correct=["pass", "ok"]))])
def list_marker_tuple_score_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value=state.metadata["value"], explanation="original")

    return score


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scorer_fn", "expected"),
    [
        pytest.param(tuple_marker_tuple_score_scorer, 1.0, id="tuple-marker"),
        pytest.param(list_marker_tuple_score_scorer, 0.0, id="list-marker"),
    ],
)
async def test_tuple_score_value_with_sequence_marker_is_rejected_before_edit(
    scorer_fn: Any, expected: float, tmp_path: Path
):
    """A saved log lists a tuple score value, so a sequence marker cannot replay faithfully."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [Sample(id="a", input="", metadata={"value": ("pass", "ok")})]
                ),
                scorer=scorer_fn(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == expected
    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    scorer_name = loaded.eval.scorers[0].name

    with pytest.raises(ValueError, match="saved log"):
        recompute_metrics(loaded)
    assert value(loaded) == expected
    with pytest.raises(ValueError, match="saved log"):
        edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == expected
    assert loaded.samples
    assert loaded.samples[0].scores
    assert loaded.samples[0].scores[scorer_name].explanation == "original"


@metric
def option_type_dict_metric(option: dict[str, Any]) -> Metric:
    def compute(scores: list[SampleScore]) -> float:
        return (
            1.0
            if isinstance(option, dict)
            and option.get("type") in {"value_to_float", "value_to_float_converter"}
            and option.get("params") == {"correct": "pass"}
            else 0.0
        )

    return compute


@scorer(
    metrics=[
        option_type_dict_metric(
            option={"type": "value_to_float", "params": {"correct": "pass"}}
        )
    ]
)
def value_to_float_option_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value="C")

    return score


@scorer(
    metrics=[
        option_type_dict_metric(
            option={"type": "value_to_float_converter", "params": {"correct": "pass"}}
        )
    ]
)
def value_to_float_converter_option_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value="C")

    return score


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scorer_fn",
    [value_to_float_option_scorer, value_to_float_converter_option_scorer],
    ids=["value_to_float", "value_to_float_converter"],
)
async def test_custom_metric_option_type_dict_reaches_metric_from_a_saved_log(
    scorer_fn: Any, tmp_path: Path
):
    """An ordinary option dictionary with a `type` field is not a recorded converter."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset([Sample(id="a", input="")]),
                scorer=scorer_fn(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == 1.0
    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    scorer_name = loaded.eval.scorers[0].name

    recompute_metrics(loaded)
    assert value(loaded) == 1.0
    edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == 1.0


@scorer(
    metrics=[accuracy(to_float=value_to_float(correct=UserDict({"verdict": "pass"})))]
)
def userdict_marker_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value={"verdict": "pass"}, explanation="original")

    return score


@pytest.mark.anyio
async def test_userdict_marker_is_rejected_before_edit(tmp_path: Path):
    """A mapping subclass sentinel is saved as null, so replay refuses before an edit."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset([Sample(id="a", input="")]),
                scorer=userdict_marker_scorer(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == 1.0
    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    metrics = cast(Any, loaded.eval.scorers[0].metrics)
    assert metrics[0].options["to_float"]["params"]["correct"] == {
        UNREPLAYABLE_SENTINEL_KEY: "UserDict"
    }
    scorer_name = loaded.eval.scorers[0].name

    with pytest.raises(ValueError, match="saved log"):
        recompute_metrics(loaded)
    assert value(loaded) == 1.0
    with pytest.raises(ValueError, match="saved log"):
        edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == 1.0
    assert loaded.samples
    assert loaded.samples[0].scores
    assert loaded.samples[0].scores[scorer_name].explanation == "original"


@scorer(
    metrics=[
        accuracy(
            to_float=value_to_float(correct={"grade": "pass", "extra": float("nan")})
        )
    ]
)
def nan_marker_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(
            value={"grade": "pass", "extra": float("nan")}, explanation="original"
        )

    return score


@pytest.mark.anyio
async def test_nan_dictionary_marker_is_rejected_before_edit(tmp_path: Path):
    """A dictionary marker containing NaN is recorded as unreplayable and refused before an edit."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset([Sample(id="a", input="")]),
                scorer=nan_marker_scorer(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == 0.0
    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    metrics = cast(Any, loaded.eval.scorers[0].metrics)
    assert metrics[0].options["to_float"]["params"]["correct"] == {
        UNREPLAYABLE_SENTINEL_KEY: "dict"
    }
    scorer_name = loaded.eval.scorers[0].name

    with pytest.raises(ValueError, match="saved log"):
        recompute_metrics(loaded)
    assert value(loaded) == 0.0
    with pytest.raises(ValueError, match="saved log"):
        edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == 0.0
    assert loaded.samples
    assert loaded.samples[0].scores
    assert loaded.samples[0].scores[scorer_name].explanation == "original"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "correct",
    [
        pytest.param(None, id="null"),
        pytest.param({"grade": {"pass": "ok"}}, id="nested-dict"),
    ],
)
async def test_non_flat_marker_parameters_are_rejected_before_edit(
    correct: Any, tmp_path: Path
):
    """A saved log carrying a top-level null or nested dictionary marker refuses replay."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [Sample(id="a", input="", metadata={"value": "pass"})]
                ),
                scorer=pass_fail_scorer(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == 1.0
    assert log.eval.scorers
    metrics = cast(Any, log.eval.scorers[0].metrics)
    metrics[0].options["to_float"]["params"]["correct"] = correct

    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    loaded_metrics = cast(Any, loaded.eval.scorers[0].metrics)
    assert loaded_metrics[0].options["to_float"]["params"]["correct"] == correct
    scorer_name = loaded.eval.scorers[0].name

    with pytest.raises(ValueError, match="saved log"):
        recompute_metrics(loaded)
    assert value(loaded) == 1.0
    with pytest.raises(ValueError, match="saved log"):
        edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == 1.0
    assert loaded.samples
    assert loaded.samples[0].scores
    assert loaded.samples[0].scores[scorer_name].explanation == "original"


@scorer(
    metrics=[accuracy(to_float=value_to_float(correct={"grade": "pass", "note": None}))]
)
def flat_dict_marker_scorer() -> Scorer:
    async def score(state: TaskState, target: Target):
        return Score(value={"grade": "pass", "note": None}, explanation="original")

    return score


@pytest.mark.anyio
async def test_flat_dictionary_marker_survives_saved_log_edit(tmp_path: Path):
    """A flat dictionary marker, with null under a key, replays the same after a round trip."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset([Sample(id="a", input="")]),
                scorer=flat_dict_marker_scorer(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == 1.0
    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    scorer_name = loaded.eval.scorers[0].name

    recompute_metrics(loaded)
    assert value(loaded) == 1.0
    edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == 1.0
    assert loaded.samples
    assert loaded.samples[0].scores
    assert loaded.samples[0].scores[scorer_name].explanation == "checked"


@pytest.mark.anyio
@pytest.mark.parametrize("corrupt", ["missing-correct", "extra-parameter"])
async def test_malformed_recorded_parameters_are_rejected_before_edit(
    corrupt: str, tmp_path: Path
):
    """A saved converter marker must carry exactly the four converter parameters."""
    log = (
        await eval_async(
            Task(
                dataset=MemoryDataset(
                    [Sample(id="a", input="", metadata={"value": "pass"})]
                ),
                scorer=pass_fail_scorer(),
                epochs=Epochs(1, []),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
    )[0]

    def value(log: EvalLog) -> float:
        assert log.results
        return next(iter(log.results.scores[0].metrics.values())).value

    assert value(log) == 1.0
    assert log.eval.scorers
    metrics = cast(Any, log.eval.scorers[0].metrics)
    params = metrics[0].options["to_float"]["params"]
    if corrupt == "missing-correct":
        del params["correct"]
    else:
        params["extra"] = "pass"

    log_file = tmp_path / "log.eval"
    await write_eval_log_async(log, str(log_file))
    loaded = await read_eval_log_async(str(log_file))
    assert loaded.eval.scorers
    loaded_metrics = cast(Any, loaded.eval.scorers[0].metrics)
    assert set(loaded_metrics[0].options["to_float"]["params"]) != set(
        VALUE_TO_FLOAT_ARG_KEYS
    )
    scorer_name = loaded.eval.scorers[0].name

    with pytest.raises(ValueError, match="saved log"):
        recompute_metrics(loaded)
    assert value(loaded) == 1.0
    with pytest.raises(ValueError, match="saved log"):
        edit_score(loaded, "a", scorer_name, ScoreEdit(explanation="checked"))
    assert value(loaded) == 1.0
    assert loaded.samples
    assert loaded.samples[0].scores
    assert loaded.samples[0].scores[scorer_name].explanation == "original"
