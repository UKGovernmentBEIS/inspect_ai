# type: ignore

import importlib
import sys
import types
from typing import Any

import pytest
from test_helpers.utils import ensure_test_package_installed, run_example

from inspect_ai import Task, eval, score, task_with
from inspect_ai._eval.task.results import eval_results
from inspect_ai._util.registry import (
    RegistryInfo,
    _registry,
    registry_add,
    registry_info,
    registry_key,
    registry_params,
)
from inspect_ai.dataset import Sample
from inspect_ai.event import ScoreEvent
from inspect_ai.log import EvalSample, Transcript, recompute_metrics
from inspect_ai.log._shards._write import _task_score_names
from inspect_ai.log._transcript import init_transcript
from inspect_ai.model import ModelName, ModelOutput
from inspect_ai.scorer import (
    SampleScore,
    Score,
    Scorer,
    Target,
    accuracy,
    cascade,
    includes,
    mean,
    multi_scorer,
    precomputed_scores,
    scorer,
    scorer_with,
    std,
    stderr,
)
from inspect_ai.scorer import score as score_conversation
from inspect_ai.scorer._score import init_scoring_context
from inspect_ai.scorer._scorer import scorer_create, scorer_metrics
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver


@scorer(metrics=[accuracy()], name="test_match")
def match() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return (
            Score(value="C")
            if state.output.completion == target.text
            else Score(value="I")
        )

    return score


def test_scorer_lookup():
    scorer = scorer_create("test_match")
    assert scorer


@scorer(metrics=[accuracy()], name="test_match_kwargs")
def match_kwargs(**kwargs) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value="C")

    return score


def test_scorer_create_replays_name_kwarg_without_collision():
    """A `**kwargs` key named `name` must survive scorer replay from a log (#4375).

    Flat capture records such a key at the top level of EvalScore.params, so
    replaying it via scorer_create must not collide with scorer_create's own
    `name` parameter.
    """
    scorer = scorer_create("test_match_kwargs", name="demo")
    assert scorer


def test_invalid_scorers_error():
    def not_async():
        def inner(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return inner

    class NotCallable:
        async def inner(self, state: TaskState, target: Target) -> Score:
            return Score(value="C")

    class NotAsyncCallable:
        def __call__(self, state: TaskState, target: Target) -> Score:
            return Score(value="C")

    for f in [not_async, NotCallable, NotAsyncCallable]:
        with pytest.raises(TypeError):
            scorer(metrics=[accuracy()], name=f.__name__)(f)()


def test_valid_scorers_succeed():
    def is_async():
        async def inner(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return inner

    class IsAsyncCallable:
        async def __call__(self, state: TaskState, target: Target) -> Score:
            return Score(value="C")

    for f in [is_async, IsAsyncCallable]:
        scorer(metrics=[accuracy()], name=f.__name__)(f)()


def test_no_scorer():
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
    )
    log = eval(tasks=task, model="mockllm/model")[0]
    assert log.samples[0].score is None


def test_scorers_module_imports() -> None:
    # other modules import `Scorers` only under TYPE_CHECKING, so nothing
    # else exercises this module at runtime
    importlib.import_module("inspect_ai.scorer._scorers")


def test_score_function():
    log = run_example("popularity.py", "mockllm/model")
    log = score(log[0], includes())
    assert log.samples[0].score.value


def test_score_package_name():
    ensure_test_package_installed()
    from inspect_package import simple_score

    task = Task(
        dataset=[Sample(input="What is the capital of Kansas?", target=["Topeka"])],
        scorer=simple_score(),
    )
    eval_log = eval(tasks=task, model="mockllm/model")[0]
    assert eval_log.results.scores[0].name == "simple_score"


def test_score_unique():
    ensure_test_package_installed()
    from inspect_package import simple_score

    task = Task(
        dataset=[Sample(input="What is the capital of Kansas?", target=["Topeka"])],
        scorer=[simple_score(), simple_score(), simple_score()],
    )
    eval_log = eval(tasks=task, model="mockllm/model")[0]

    assert eval_log.results.scores[0].name == "simple_score"
    assert eval_log.results.scores[1].name == "simple_score1"
    assert eval_log.results.scores[2].name == "simple_score2"


def test_recompute_duplicate_scorer_names():
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[match(), match()],
        epochs=2,
    )
    eval_log = eval(tasks=task, model="mockllm/model", display="none")[0]
    assert eval_log.results is not None

    before = [score.name for score in eval_log.results.scores]
    assert before == ["test_match", "test_match1"]

    recompute_metrics(eval_log)
    assert [score.name for score in eval_log.results.scores] == before


@scorer(metrics={"correct": [mean()], "concise": [mean()]})
def answer_quality() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"correct": 1, "concise": 0})

    return score


@solver
def interim_scoring() -> Solver:
    """Score mid-sample with the task's scorers."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await score_conversation(state)
        return state

    return solve


def _named_task(**task_args: Any) -> Task:
    return Task(
        dataset=[
            Sample(input="Say hello.", target="Hello", id=1),
            Sample(input="Say bye.", target="Bye", id=2),
        ],
        scorer={"strict": match(), "loose": includes()},
        **task_args,
    )


def _final_score_events(sample: EvalSample) -> list[str | None]:
    return [
        event.scorer
        for event in sample.events
        if isinstance(event, ScoreEvent) and not event.intermediate
    ]


def test_task_scorer_dict_names_scores() -> None:
    """Dict keys name sample scores, score events, results, reductions and the header."""
    log = eval(_named_task(epochs=2), model="mockllm/model", display="none")[0]
    assert log.status == "success"
    assert log.samples is not None and len(log.samples) == 4
    assert log.results is not None and log.reductions is not None
    assert log.eval.scorers is not None

    for sample in log.samples:
        assert sample.scores is not None
        assert list(sample.scores) == ["strict", "loose"]
        assert _final_score_events(sample) == ["strict", "loose"]

    assert [(s.name, s.scorer) for s in log.results.scores] == [
        ("strict", "strict"),
        ("loose", "loose"),
    ]
    assert [(r.scorer, len(r.samples)) for r in log.reductions] == [
        ("strict", 2),
        ("loose", 2),
    ]
    assert [(s.name, s.score_name) for s in log.eval.scorers] == [
        ("test_match", "strict"),
        ("includes", "loose"),
    ]

    # metrics recomputed from the header and samples keep the names
    before = log.results.model_dump()
    recompute_metrics(log)
    assert log.results.model_dump() == before
    assert [r.scorer for r in log.reductions] == ["strict", "loose"]


def test_task_scorer_dict_names_one_scorer_twice() -> None:
    """The same scorer under two keys gets both names, not generated ones."""
    includes_twice = includes()
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer={"first": includes_twice, "second": includes_twice},
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [s.name for s in log.results.scores] == ["first", "second"]


def test_task_scorer_list_names_are_unchanged() -> None:
    """A list of scorers still gets generated names, and the header records none."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[includes(), includes()],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.samples is not None and log.results is not None
    assert log.eval.scorers is not None
    assert list(log.samples[0].scores or {}) == ["includes", "includes1"]
    assert _final_score_events(log.samples[0]) == ["includes", "includes1"]
    assert [s.name for s in log.results.scores] == ["includes", "includes1"]
    assert [s.score_name for s in log.eval.scorers] == [None, None]


def test_task_scorer_dict_names_metrics_dict_scores() -> None:
    """A scorer with a dict of metrics reports each value under the dict key."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer={"quality": answer_quality(), "loose": includes()},
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.samples is not None and log.results is not None
    assert list(log.samples[0].scores or {}) == ["quality", "loose"]
    assert [(s.name, s.scorer) for s in log.results.scores] == [
        ("correct", "quality"),
        ("concise", "quality"),
        ("loose", "loose"),
    ]


def test_task_scorer_dict_names_task_metrics() -> None:
    """Task metrics that override the scorers' metrics apply under the dict keys."""
    log = eval(_named_task(metrics=[mean()]), model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("strict", ["mean"]),
        ("loose", ["mean"]),
    ]


def test_task_scorer_dict_name_is_headline_scorer() -> None:
    """`headline_metric` addresses a scorer by its dict key."""
    log = eval(
        _named_task(headline_metric="loose"), model="mockllm/model", display="none"
    )[0]
    assert log.results is not None and log.results.headline is not None
    assert log.results.headline.scorer == "loose"


def test_task_scorer_dict_names_intermediate_scores() -> None:
    """`score()` called from a solver records events under the dict keys."""
    log = eval(
        _named_task(solver=[generate(), interim_scoring()]),
        model="mockllm/model",
        display="none",
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    for sample in log.samples:
        intermediate = [
            event.scorer
            for event in sample.events
            if isinstance(event, ScoreEvent) and event.intermediate
        ]
        assert intermediate == ["strict", "loose"]
        assert _final_score_events(sample) == ["strict", "loose"]


def test_task_scorer_list_names_intermediate_scores() -> None:
    """`score()` called from a solver keeps generated names for a list of scorers."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        solver=[generate(), interim_scoring()],
        scorer=[includes(), includes()],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.samples is not None
    intermediate = [
        event.scorer
        for event in log.samples[0].events
        if isinstance(event, ScoreEvent) and event.intermediate
    ]
    assert intermediate == ["includes", "includes1"]


def test_task_scorer_dict_unscored_eval_records_names() -> None:
    """An eval run without scoring records the names for a later scoring run."""
    log = eval(_named_task(), model="mockllm/model", display="none", score=False)[0]
    assert log.results is None or log.results.scores == []
    assert log.eval.scorers is not None
    assert [s.score_name for s in log.eval.scorers] == ["strict", "loose"]


def test_task_scorer_assigned_dict_names_scores() -> None:
    """A dict assigned to `task.scorer` names scores as one passed to `Task` does."""
    task = _named_task()
    task.scorer = {"first": match(), "second": includes()}
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.status == "success"
    assert log.samples is not None and log.results is not None
    assert log.eval.scorers is not None
    assert [list(sample.scores or {}) for sample in log.samples] == [
        ["first", "second"],
        ["first", "second"],
    ]
    assert [score.name for score in log.results.scores] == ["first", "second"]
    assert [s.score_name for s in log.eval.scorers] == ["first", "second"]


def test_task_scorer_changed_in_place_is_error() -> None:
    """Names that no longer line up with `task.scorer` fail before any sample runs."""
    task = _named_task()
    assert task.scorer is not None
    task.scorer.append(includes())
    with pytest.raises(ValueError, match="3 scorers but 2 score names"):
        eval(task, model="mockllm/model", display="none")


def test_scorer_with_names_scores_in_task() -> None:
    """`scorer_with()` names scores, events, results, reductions, and header entries."""
    task = Task(
        dataset=[
            Sample(input="Say hello.", target="Hello", id=1),
            Sample(input="Say bye.", target="Bye", id=2),
        ],
        scorer=[
            scorer_with(match(), "strict"),
            scorer_with(includes(), name="loose"),
        ],
        epochs=2,
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.status == "success"
    assert log.samples is not None and len(log.samples) == 4
    assert log.results is not None and log.reductions is not None
    assert log.eval.scorers is not None

    for sample in log.samples:
        assert sample.scores is not None
        assert list(sample.scores) == ["strict", "loose"]
        assert _final_score_events(sample) == ["strict", "loose"]

    assert [(s.name, s.scorer) for s in log.results.scores] == [
        ("strict", "strict"),
        ("loose", "loose"),
    ]
    assert [(r.scorer, len(r.samples)) for r in log.reductions] == [
        ("strict", 2),
        ("loose", 2),
    ]
    assert [(s.name, s.score_name, s.metadata) for s in log.eval.scorers] == [
        ("test_match", "strict", {}),
        ("includes", "loose", {}),
    ]

    before = log.results.model_dump()
    recompute_metrics(log)
    assert log.results.model_dump() == before
    assert [r.scorer for r in log.reductions] == ["strict", "loose"]


def test_scorer_with_does_not_mutate_original_scorer() -> None:
    """Adapting one scorer instance multiple times leaves the original unchanged."""
    base = includes()
    first = scorer_with(base, "first", metrics=[mean()])
    second = scorer_with(base, "second")

    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[first, second, base],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("first", ["mean"]),
        ("second", ["accuracy", "stderr"]),
        ("includes", ["accuracy", "stderr"]),
    ]

    plain_task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=base,
    )
    plain_log = eval(plain_task, model="mockllm/model", display="none")[0]
    assert plain_log.results is not None and plain_log.eval.scorers is not None
    assert [(s.name, list(s.metrics)) for s in plain_log.results.scores] == [
        ("includes", ["accuracy", "stderr"])
    ]
    assert [s.score_name for s in plain_log.eval.scorers] == [None]


def test_scorer_with_metrics_override_and_chaining() -> None:
    """`scorer_with()` overrides metrics per scorer and preserves earlier adaptations."""
    adapted_metrics_only = scorer_with(match(), metrics=(mean(),))
    chained = scorer_with(scorer_with(includes(), name="custom_inc"), metrics=[mean()])

    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[adapted_metrics_only, chained],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None and log.eval.scorers is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("test_match", ["mean"]),
        ("custom_inc", ["mean"]),
    ]
    assert [(s.name, s.score_name) for s in log.eval.scorers] == [
        ("test_match", "test_match"),
        ("includes", "custom_inc"),
    ]

    metrics_only_task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=adapted_metrics_only,
    )
    metrics_only_log = eval(metrics_only_task, model="mockllm/model", display="none")[0]
    assert (
        metrics_only_log.results is not None
        and metrics_only_log.eval.scorers is not None
    )
    assert [(s.name, list(s.metrics)) for s in metrics_only_log.results.scores] == [
        ("test_match", ["mean"])
    ]
    assert [s.score_name for s in metrics_only_log.eval.scorers] == [None]


@scorer(metrics=[accuracy()])
def dynamic_named_grader(variant: str | None = None, use_mean: bool = False) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value="C")

    if variant is not None or use_mean:
        return scorer_with(
            score,
            name=f"dynamic_named_grader:{variant}" if variant is not None else None,
            metrics=[mean()] if use_mean else None,
        )
    return score


def test_scorer_with_dynamic_name_and_metrics_inside_factory() -> None:
    """A `@scorer` factory can compute its score name and metrics via `scorer_with()`."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[
            dynamic_named_grader(variant="gpt-4"),
            dynamic_named_grader(variant="gemini", use_mean=True),
            dynamic_named_grader(),
        ],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None and log.eval.scorers is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("dynamic_named_grader:gpt-4", ["accuracy"]),
        ("dynamic_named_grader:gemini", ["mean"]),
        ("dynamic_named_grader", ["accuracy"]),
    ]
    assert [(s.name, s.score_name, s.options) for s in log.eval.scorers] == [
        ("dynamic_named_grader", "dynamic_named_grader:gpt-4", {"variant": "gpt-4"}),
        (
            "dynamic_named_grader",
            "dynamic_named_grader:gemini",
            {"variant": "gemini", "use_mean": True},
        ),
        ("dynamic_named_grader", "dynamic_named_grader", {}),
    ]

    rebuilt = scorer_create("dynamic_named_grader", variant="gpt-4", use_mean=True)
    rebuilt_log = eval(
        Task(
            dataset=[Sample(input="Say hello.", target="Hello")],
            scorer=rebuilt,
        ),
        model="mockllm/model",
        display="none",
    )[0]
    assert rebuilt_log.results is not None
    assert [(s.name, list(s.metrics)) for s in rebuilt_log.results.scores] == [
        ("dynamic_named_grader:gpt-4", ["mean"])
    ]


def test_scorer_with_mixed_named_and_unnamed_avoids_collision() -> None:
    """An unnamed scorer avoids colliding with an explicit `scorer_with()` name."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[match(), scorer_with(includes(), "test_match")],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None and log.eval.scorers is not None
    assert [s.name for s in log.results.scores] == ["test_match1", "test_match"]
    assert [(s.name, s.score_name) for s in log.eval.scorers] == [
        ("test_match", "test_match1"),
        ("includes", "test_match"),
    ]


def test_scorer_with_dict_key_takes_precedence_and_keeps_metrics() -> None:
    """A dict key overrides `scorer_with()`'s name while keeping its metrics."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer={
            "explicit": scorer_with(match(), name="inner", metrics=[mean()]),
            "other": includes(),
        },
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None and log.eval.scorers is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("explicit", ["mean"]),
        ("other", ["accuracy", "stderr"]),
    ]
    assert [s.score_name for s in log.eval.scorers] == ["explicit", "other"]


def test_scorer_with_single_intermediate_and_headline() -> None:
    """Single `scorer_with()` names intermediate `score()` events and `headline_metric`."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        solver=[generate(), interim_scoring()],
        scorer=scorer_with(match(), "strict"),
        headline_metric="strict",
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.status == "success"
    assert log.samples is not None and log.results is not None
    assert log.results.headline is not None
    assert log.results.headline.scorer == "strict"
    intermediate = [
        event.scorer
        for event in log.samples[0].events
        if isinstance(event, ScoreEvent) and event.intermediate
    ]
    assert intermediate == ["strict"]
    assert _final_score_events(log.samples[0]) == ["strict"]


def test_scorer_with_callable_instance_and_multi_scorer() -> None:
    """`scorer_with()` works with async callable instances and `multi_scorer()`."""

    class AsyncScorerInstance:
        def __init__(self, marker: str) -> None:
            self.marker = marker

        async def __call__(self, state: TaskState, target: Target) -> Score:
            return Score(value="C", metadata={"marker": self.marker})

    @scorer(metrics=[accuracy()])
    def class_based_scorer(marker: str) -> Scorer:
        return scorer_with(AsyncScorerInstance(marker), name=f"cls:{marker}")

    combined = scorer_with(
        multi_scorer([scorer_with(match(), metrics=[mean()]), includes()], "mode"),
        name="panel",
    )
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[class_based_scorer("v1"), combined],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.samples is not None and log.results is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("cls:v1", ["accuracy"]),
        ("panel", ["mean"]),
    ]
    assert log.samples[0].scores is not None
    assert log.samples[0].scores["cls:v1"].metadata == {"marker": "v1"}


def test_scorer_with_list_append_and_validation_errors() -> None:
    """Validation rejects empty/duplicate names, non-scorers, and bad metrics."""
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[scorer_with(match(), "strict")],
    )
    assert task.scorer is not None
    task.scorer.append(scorer_with(includes(), "loose"))
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [s.name for s in log.results.scores] == ["strict", "loose"]

    with pytest.raises(ValueError, match="Duplicate score names: dup"):
        Task(
            dataset=[Sample(input="Say hello.", target="Hello")],
            scorer=[scorer_with(match(), "dup"), scorer_with(includes(), "dup")],
        )

    with pytest.raises(ValueError, match="non-empty string"):
        scorer_with(match(), name="")

    with pytest.raises(TypeError, match="Expected a Scorer, got registered solver"):
        scorer_with(generate(), name="bad")

    with pytest.raises(TypeError, match="async Scorer callable"):
        scorer_with(lambda state, target: Score(value="C"), name="bad")

    with pytest.raises(TypeError, match="metrics"):
        scorer_with(match(), metrics="accuracy")

    async def unregistered(state: TaskState, target: Target) -> Score:
        return Score(value="C")

    wrapped_unregistered = scorer_with(unregistered, name="unreg")
    with pytest.raises(TypeError, match="Unexpected scorer type"):
        Task(
            dataset=[Sample(input="Say hello.", target="Hello")],
            scorer=wrapped_unregistered,
        )

    class PlainAsyncClass:
        async def __call__(self, state: TaskState, target: Target) -> Score:
            return Score(value="C")

    @scorer(metrics=[accuracy()])
    class DecoratedAsyncClass:
        async def __call__(self, state: TaskState, target: Target) -> Score:
            return Score(value="C")

    with pytest.raises(TypeError, match="not a class"):
        scorer_with(PlainAsyncClass, name="bad_cls")

    with pytest.raises(TypeError, match="scorer factory"):
        scorer_with(match, name="bad_factory")

    with pytest.raises(TypeError, match="scorer factory"):
        scorer_with(DecoratedAsyncClass, name="bad_decorated_cls")

    with pytest.raises(TypeError, match="metric group key must be a str"):
        scorer_with(match(), metrics={123: [mean()]})

    with pytest.raises(TypeError, match="metric group key must be a str"):
        scorer_with(match(), metrics=[{123: [mean()]}])

    with pytest.raises(TypeError, match="uncalled metric factory"):
        scorer_with(match(), metrics=[mean])

    with pytest.raises(TypeError, match="uncalled metric factory"):
        scorer_with(match(), metrics={"a": [mean]})

    with pytest.raises(TypeError, match="got registered scorer"):
        scorer_with(match(), metrics=[match()])

    with pytest.raises(TypeError, match="metric group must be a sequence"):
        scorer_with(match(), metrics={"a": mean()})


def test_scorer_with_chained_nested_and_shared_factories() -> None:
    """Chained `scorer_with()`, nested `@scorer` factories, and shared scorers keep metrics."""

    @scorer(metrics=[accuracy()])
    def chained_factory() -> Scorer:
        return scorer_with(scorer_with(match(), metrics=[mean()]), name="chained")

    @scorer(metrics=[accuracy()])
    def inner_factory() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return scorer_with(score, name="nested_inner", metrics=[mean()])

    @scorer(metrics=[std()])
    def outer_passthrough() -> Scorer:
        return inner_factory()

    @scorer(metrics=[std()])
    def outer_override() -> Scorer:
        return scorer_with(inner_factory(), name="outer_custom", metrics=[stderr()])

    shared = scorer_with(match(), metrics=[mean()])

    @scorer(metrics=[accuracy()])
    def shared_factory() -> Scorer:
        return shared

    first_shared = shared_factory()
    second_shared = shared_factory()
    assert [registry_info(m).name for m in scorer_metrics(first_shared)] == [
        "inspect_ai/mean"
    ]
    assert [registry_info(m).name for m in scorer_metrics(second_shared)] == [
        "inspect_ai/mean"
    ]

    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[chained_factory(), outer_passthrough(), outer_override()],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("chained", ["mean"]),
        ("nested_inner", ["mean"]),
        ("outer_custom", ["stderr"]),
    ]


def test_scorer_with_dict_mixed_empty_metrics_and_noop() -> None:
    """`scorer_with()` supports dict/mixed metrics, empty metrics, and no-op wrapping."""

    @scorer(metrics={"correct": [accuracy()], "concise": [accuracy()]})
    def rubric_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value={"correct": 1.0, "concise": 0.5})

        return score

    dict_metrics = scorer_with(
        rubric_scorer(),
        name="rubric_dict",
        metrics={"correct": [mean()], "concise": [std()]},
    )
    mixed_metrics = scorer_with(
        rubric_scorer(),
        name="rubric_mixed",
        metrics=[{"correct": [mean()]}, {"concise": [std()]}],
    )
    empty_metrics = scorer_with(match(), name="no_metrics", metrics=[])

    base = match()
    noop = scorer_with(base)
    assert noop is not base
    assert registry_info(noop).name == registry_info(base).name
    assert registry_params(noop) == registry_params(base)

    task = Task(
        dataset=[
            Sample(input="Say hello.", target="Hello", id=1),
            Sample(input="Say bye.", target="Bye", id=2),
        ],
        scorer=[dict_metrics, mixed_metrics, empty_metrics, noop],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None and log.eval.scorers is not None
    by_scorer = [(s.scorer, s.name, list(s.metrics)) for s in log.results.scores]
    assert ("rubric_dict", "correct", ["mean"]) in by_scorer
    assert ("rubric_dict", "concise", ["std"]) in by_scorer
    assert ("rubric_mixed", "correct", ["mean"]) in by_scorer
    assert ("rubric_mixed", "concise", ["std"]) in by_scorer
    assert "no_metrics" not in {s.scorer for s in log.results.scores}
    assert ("test_match", "test_match", ["accuracy"]) in by_scorer
    assert log.samples is not None and log.samples[0].scores is not None
    assert "no_metrics" in log.samples[0].scores
    assert log.eval.scorers[2].metrics == []

    before = log.results.model_dump()
    recompute_metrics(log)
    assert log.results.model_dump() == before


def test_scorer_with_task_lifecycle_and_shards() -> None:
    """`scorer_with()` integrates with `task_with`, `task.scorer`, task `metrics`, `score=False`, and shards."""
    base_task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer={"dict_name": match()},
    )
    base_task.scorer = scorer_with(match(), "replaced")
    assert _task_score_names(base_task) == ["replaced"]

    copied = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=base_task.scorer,
    )
    assert _task_score_names(copied) == ["replaced"]

    adapted = task_with(
        Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match()),
        scorer=scorer_with(match(), "via_task_with", metrics=[mean()]),
    )
    log = eval(adapted, model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("via_task_with", ["mean"])
    ]

    # Task-level metrics override scorer_with() metrics while keeping its name,
    # and clear any stale metrics override if the scorer is later re-wrapped.
    task_override = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=scorer_with(match(), "named_only", metrics=[mean()]),
        metrics=[std()],
    )
    override_log = eval(task_override, model="mockllm/model", display="none")[0]
    assert override_log.results is not None
    assert [(s.name, list(s.metrics)) for s in override_log.results.scores] == [
        ("named_only", ["std"])
    ]

    @scorer(metrics=[accuracy()])
    def rewrap_after_task_override() -> Scorer:
        assert task_override.scorer is not None
        return scorer_with(task_override.scorer[0], name="rewrapped")

    assert [
        registry_info(m).name for m in scorer_metrics(rewrap_after_task_override())
    ] == ["inspect_ai/accuracy"]

    # Appending a duplicate scorer_with() name to task.scorer fails before scoring
    dup_task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=[scorer_with(match(), "dup")],
    )
    assert dup_task.scorer is not None
    dup_task.scorer.append(scorer_with(includes(), "dup"))
    with pytest.raises(ValueError, match="Duplicate score names: dup"):
        eval(dup_task, model="mockllm/model", display="none")

    # Deferred scoring (`score=False`) still records scorer_with() name and metrics
    unscored_task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        scorer=scorer_with(match(), "deferred", metrics=[mean()]),
    )
    unscored_log = eval(
        unscored_task, model="mockllm/model", display="none", score=False
    )[0]
    assert unscored_log.eval.scorers is not None
    assert unscored_log.eval.scorers[0].score_name == "deferred"
    assert unscored_log.eval.scorers[0].metrics is not None
    assert [m.name for m in unscored_log.eval.scorers[0].metrics] == ["inspect_ai/mean"]


def test_scorer_with_direct_eval_results() -> None:
    """`eval_results()` uses `scorer_with()` names and metrics when `scorer_names` is omitted."""
    scorers = [
        scorer_with(match(), "direct_strict", metrics=[mean()]),
        scorer_with(includes(), "direct_loose", metrics=[accuracy()]),
    ]
    sample_scores = [
        {
            "direct_strict": SampleScore(score=Score(value="C"), sample_id=1),
            "direct_loose": SampleScore(score=Score(value="I"), sample_id=1),
        }
    ]
    results, _ = eval_results(
        samples=1,
        scores=sample_scores,
        reducers=None,
        scorers=scorers,
        metrics=None,
    )
    assert [(s.name, s.scorer, list(s.metrics)) for s in results.scores] == [
        ("direct_strict", "direct_strict", ["mean"]),
        ("direct_loose", "direct_loose", ["accuracy"]),
    ]


async def test_scorer_with_direct_init_scoring_context() -> None:
    """`init_scoring_context()` uses `scorer_with()` names when `scorer_names` is omitted."""
    transcript = Transcript()
    init_transcript(transcript)
    init_scoring_context(
        [scorer_with(match(), "ctx_strict"), includes()],
        Target("Hello"),
    )
    state = TaskState(
        model=ModelName("mockllm/model"),
        sample_id=1,
        epoch=1,
        input="Say hello.",
        messages=[],
        output=ModelOutput.from_content("mockllm/model", "Hello"),
    )
    scores = await score_conversation(state)
    assert len(scores) == 2
    score_events = [
        event.scorer for event in transcript.events if isinstance(event, ScoreEvent)
    ]
    assert score_events == ["ctx_strict", "includes"]


def test_scorer_with_adapts_registered_scanner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`scorer_with()` converts a registered `inspect_scout` scanner via `as_scorer()`."""

    def dummy_scanner(transcript: Any) -> Any:
        return transcript

    registry_add(dummy_scanner, RegistryInfo(type="scanner", name="dummy_scanner"))
    try:

        @scorer(metrics=[accuracy()])
        def scanner_backed() -> Scorer:
            async def score(state: TaskState, target: Target) -> Score:
                return Score(value="C")

            return score

        fake_scout = types.ModuleType("inspect_scout")
        called_with: list[Any] = []

        def fake_as_scorer(scanner: Any) -> Scorer:
            called_with.append(scanner)
            return scanner_backed()

        fake_scout.as_scorer = fake_as_scorer
        monkeypatch.setitem(sys.modules, "inspect_scout", fake_scout)

        adapted = scorer_with(dummy_scanner, name="scan:v1", metrics=[mean()])
        assert called_with == [dummy_scanner]
        log = eval(
            Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=adapted),
            model="mockllm/model",
            display="none",
        )[0]
        assert log.results is not None
        assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
            ("scan:v1", ["mean"])
        ]
    finally:
        _registry.pop(registry_key("scanner", "dummy_scanner"), None)


def test_scorer_with_cascade_precomputed_and_sync_score(tmp_path: Any) -> None:
    """`scorer_with()` works with `cascade()`, `precomputed_scores()`, and sync `score()`."""
    import json

    scores_file = tmp_path / "scores.json"
    scores_file.write_text(json.dumps([{"id": 1, "value": 1}]), encoding="utf-8")

    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello", id=1)],
        scorer=[
            scorer_with(cascade(first=match(), second=includes()), "cascaded"),
            scorer_with(
                precomputed_scores(scores_file.as_posix()),
                "human",
                metrics=[mean()],
            ),
        ],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.results is not None
    assert [(s.name, list(s.metrics)) for s in log.results.scores] == [
        ("cascaded", ["accuracy", "stderr"]),
        ("human", ["mean"]),
    ]

    rescored = score(
        log,
        scorer_with(match(), "sync_named", metrics=[mean()]),
        action="append",
        model="mockllm/model",
    )
    assert rescored.results is not None
    assert rescored.results.scores[-1].name == "sync_named"
    assert list(rescored.results.scores[-1].metrics) == ["mean"]
