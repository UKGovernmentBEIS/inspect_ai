# type: ignore

import importlib

import pytest
from test_helpers.utils import ensure_test_package_installed, run_example

from inspect_ai import Task, eval, score
from inspect_ai.dataset import Sample
from inspect_ai.log import recompute_metrics
from inspect_ai.scorer import Score, Scorer, Target, accuracy, includes, scorer
from inspect_ai.scorer._scorer import scorer_create
from inspect_ai.solver import TaskState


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
