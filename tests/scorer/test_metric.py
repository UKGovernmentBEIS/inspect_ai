import math
from typing import Any, Callable, Literal, cast

import pytest
from pydantic import BaseModel

from inspect_ai import Epochs, Task, eval, score
from inspect_ai._eval.task.results import eval_results
from inspect_ai._util.constants import PKG_NAME
from inspect_ai._util.json import to_json_str_safe
from inspect_ai._util.registry import registry_info
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalScore
from inspect_ai.scorer import (
    Metric,
    Score,
    Scorer,
    ScoreReducer,
    Value,
    accuracy,
    at_least,
    frequency,
    includes,
    majority_score,
    match,
    max_score,
    mean,
    mean_score,
    metric,
    mode_score,
    scorer,
    std,
    value_to_float,
    var,
)
from inspect_ai.scorer._metric import (
    MetricDeprecated,
    MetricProtocol,
    SampleScore,
    ScoreEdit,
    metric_create,
)
from inspect_ai.scorer._metrics import aggregate, grouped
from inspect_ai.scorer._metrics.std import (
    _t_inv_cdf,
    bootstrap_stderr,
    ci,
    ci_wilson,
    stderr,
)
from inspect_ai.scorer._target import Target
from inspect_ai.solver._task_state import TaskState

# declare some metrics using the various forms supported (function,
# function returning Metric, class deriving from Metric) as well
# as using implicit and explicit names


@metric
def accuracy1(correct: str = "C") -> Metric:
    def metric(scores: list[SampleScore]) -> int | float:
        return 1

    return metric


@metric(name="accuracy2")
def acc_fn(correct: str = "C") -> Metric:
    def metric(scores: list[SampleScore]) -> int | float:
        return 1

    return metric


@metric
class Accuracy3(MetricDeprecated):
    def __init__(self, correct: str = "C") -> None:
        self.correct = correct

    def __call__(self, scores: list[Score]) -> int | float:
        return 1


@metric(name="accuracy4")
class AccuracyNamedCls(MetricProtocol):
    def __init__(self, correct: str = "C") -> None:
        self.correct = correct

    def __call__(self, scores: list[SampleScore]) -> int | float:
        return 1


@metric
def list_metric() -> Metric:
    def metric(scores: list[SampleScore]) -> Value:
        return [1, 2, 3]

    return metric


@metric
def deprecated_metric() -> Metric:
    def metric(scores: list[Score]) -> Value:
        return len(scores)

    return metric


@metric
def dict_metric() -> Metric:
    def metric(scores: list[SampleScore]) -> Value:
        return {"one": 1, "two": 2, "three": 3}

    return metric


@metric
def str_metric() -> Metric:
    def metric(scores: list[SampleScore]) -> Value:
        return "0.85"

    return metric


@metric
def tuple_metric() -> Metric:
    def metric(scores: list[SampleScore]) -> Value:
        return (10, 20)

    return metric


def test_metric_registry() -> None:
    registry_assert(accuracy1, "accuracy1")
    registry_assert(acc_fn, "accuracy2")
    registry_assert(Accuracy3, "Accuracy3")
    registry_assert(AccuracyNamedCls, "accuracy4")


def test_metric_call() -> None:
    registry_assert(accuracy1(), "accuracy1")
    registry_assert(acc_fn(), "accuracy2")
    registry_assert(Accuracy3(), "Accuracy3")
    registry_assert(AccuracyNamedCls(), "accuracy4")


def test_metric_create() -> None:
    metric_create_assert("accuracy1", correct="C")
    metric_create_assert("accuracy1", correct="C")
    metric_create_assert("Accuracy3", correct="C")
    metric_create_assert("accuracy4", correct="C")


@metric
def kwargs_metric(**kwargs: Any) -> Metric:
    def metric(scores: list[SampleScore]) -> int | float:
        return 1

    return metric


def test_metric_create_replays_name_kwarg_without_collision() -> None:
    """A `**kwargs` key named `name` must survive metric replay from a log (#4375).

    Flat capture records such a key at the top level of the log's metric
    options, so replaying it must not collide with metric_create's own
    `name` parameter.
    """
    metric = metric_create("kwargs_metric", name="demo")
    assert metric([]) == 1


def test_inspect_metrics() -> None:
    registry_assert(accuracy, f"{PKG_NAME}/accuracy")
    registry_assert(accuracy(), f"{PKG_NAME}/accuracy")


def test_deprecated_metric() -> None:
    def check_log(log):
        assert log.results and (
            list(log.results.scores[0].metrics.keys()) == ["deprecated_metric"]
        )

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=match(),
        metrics=[deprecated_metric()],
    )

    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


def test_list_metric() -> None:
    def check_log(log):
        assert log.results and (
            list(log.results.scores[0].metrics.keys())
            == ["list_metric-1", "list_metric-2", "list_metric-3"]
        )

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=match(),
        metrics=[list_metric()],
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


@pytest.mark.parametrize(
    "value,leaf",
    [
        (float("nan"), lambda v: v),
        (float("inf"), lambda v: v),
        ([float("nan"), 1.0], lambda v: v[0]),
        ({"a": float("nan"), "b": 1.0}, lambda v: v["a"]),
        ({"a": float("-inf"), "b": 1.0}, lambda v: v["a"]),
    ],
)
def test_score_non_finite_value_round_trip(value: Value, leaf: Any) -> None:
    """Non-finite score values survive JSON serialization in every shape.

    Serialized as JSON constants (NaN/Infinity) rather than null, via both
    model_dump_json and the to_json_safe log write path.
    """
    score = Score(value=value)
    for wire in (score.model_dump_json(exclude_none=True), to_json_str_safe(score)):
        assert "null" not in wire
        restored = Score.model_validate_json(wire)
        original, roundtripped = leaf(score.value), leaf(restored.value)
        if math.isnan(original):
            assert math.isnan(roundtripped)
        else:
            assert roundtripped == original


def test_score_none_and_nan_dict_leaves_round_trip() -> None:
    """A dictionary score keeps None (missing) and NaN (unscored) distinct when persisted."""
    score = Score(value={"missing": None, "unscored": float("nan"), "scored": 1.0})
    for wire in (score.model_dump_json(exclude_none=True), to_json_str_safe(score)):
        restored = Score.model_validate_json(wire).as_dict()
        assert restored["missing"] is None
        assert isinstance(restored["unscored"], float)
        assert math.isnan(restored["unscored"])
        assert restored["scored"] == 1.0


def test_score_edit_non_finite_value_round_trip() -> None:
    edit = ScoreEdit(value=[float("nan"), 1.0])
    restored = ScoreEdit.model_validate_json(edit.model_dump_json())
    assert isinstance(restored.value, list)
    assert math.isnan(cast(float, restored.value[0]))


def test_dict_metric() -> None:
    def check_log(log):
        assert log.results and (
            list(log.results.scores[0].metrics.keys()) == ["one", "two", "three"]
        )

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=match(),
        metrics=[dict_metric()],
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


def test_str_metric() -> None:
    def check_log(log):
        assert log.results
        score = log.results.scores[0]
        assert list(score.metrics.keys()) == ["str_metric"]
        assert score.metrics["str_metric"].value == pytest.approx(0.85)

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=match(),
        metrics=[str_metric()],
    )

    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


def test_tuple_metric() -> None:
    def check_log(log):
        assert log.results
        score = log.results.scores[0]
        assert list(score.metrics.keys()) == ["tuple_metric-1", "tuple_metric-2"]
        assert score.metrics["tuple_metric-1"].value == 10.0
        assert score.metrics["tuple_metric-2"].value == 20.0

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=match(),
        metrics=[tuple_metric()],
    )

    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


def test_dict_scorer_str_and_tuple_metrics() -> None:
    @scorer(metrics={"a": [str_metric()], "b": [tuple_metric()]})
    def my_dict_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value={"a": 1.0, "b": 2.0})

        return score

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2"])],
        scorer=my_dict_scorer(),
    )

    log = eval(tasks=task, model="mockllm/model")[0]
    assert log.results
    scores_by_name = {s.name: s for s in log.results.scores}
    assert scores_by_name["a"].metrics["str_metric"].value == pytest.approx(0.85)
    assert scores_by_name["b"].metrics["tuple_metric_0"].value == 10.0
    assert scores_by_name["b"].metrics["tuple_metric_1"].value == 20.0


def test_alternative_metrics() -> None:
    # check that we get the alternative metrics
    def check_log(log):
        assert log.results and (
            list(log.results.scores[0].metrics.keys())
            == [
                "accuracy",
                "accuracy1",
                "Accuracy3",
                "std",
            ]
        )

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=match(),
        metrics=[accuracy(), accuracy1(), Accuracy3(), std()],
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)

    # eval log w/ different scorer (that still uses accuracy)
    log = score(log, scorers=[includes()])
    check_log(log)


@metric
def complex_metric() -> Metric:
    def metric(scores: list[SampleScore]) -> int | float:
        total = 0.0
        for complex_score in scores:
            if isinstance(complex_score.score.value, dict):
                total = (
                    total
                    + cast(int, complex_score.score.value["one"])
                    + cast(int, complex_score.score.value["two"])
                    + cast(int, complex_score.score.value["three"])
                )
        return total

    return metric


@scorer(
    metrics=[
        {"one": [mean()], "two": [mean(), std()], "three": [mean(), std()]},
        complex_metric(),
    ]
)
def complex_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"one": 1, "two": 2, "three": 3})

    return score


def test_complex_metrics() -> None:
    def check_log(log):
        assert len(log.results.scores) == 4
        assert log.results.scores[0].name == "complex_scorer"
        assert log.results.scores[0].metrics["complex_metric"].value == 6

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=complex_scorer(),
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


@scorer(
    metrics=[
        {"*": [mean()]},
    ]
)
def wildcard_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"one": 1, "two": 2, "three": 3})

    return score


def test_wildcard() -> None:
    def check_log(log):
        assert len(log.results.scores) == 4
        assert log.results.scores[1].name == "one"
        assert log.results.scores[1].metrics["mean"].value == 1

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=wildcard_scorer(),
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


def registry_assert(metric: Metric | Callable[..., Metric], name: str) -> None:
    info = registry_info(metric)
    assert info.name == name


def metric_create_assert(name: str, **kwargs: Any) -> None:
    metric = metric_create(name, **kwargs)
    assert metric([]) == 1


def test_accuracy_handles_empty_scores() -> None:
    # An empty score list must not raise; mirror the std()/var() convention of
    # returning 0 for insufficient data instead of a ZeroDivisionError.
    assert accuracy()([]) == 0.0


@metric
def nested_dict_metric(correct: str = "C") -> Metric:
    def metric(scores: list[SampleScore]) -> Value:
        return {"key1": 1.0, "key2": 2.0}

    return metric


@scorer(
    metrics=[
        {"*": [nested_dict_metric()]},
    ]
)
def nested_dict_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"one": 1, "two": 2, "three": 3})

    return score


def test_nested_dict_metrics() -> None:
    def check_log(log):
        assert len(log.results.scores) == 4
        assert log.results.scores[1].name == "one"
        assert len(log.results.scores[1].metrics.values()) == 2
        m = log.results.scores[1].metrics["nested_dict_metric_key1"]
        assert m.name == "key1"
        assert m.group == "nested_dict_metric"

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=nested_dict_scorer(),
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


@metric
def nested_list_metric(correct: str = "C") -> Metric:
    def metric(scores: list[SampleScore]) -> Value:
        return [1.0, 2.0]

    return metric


@scorer(
    metrics=[
        {"*": [nested_list_metric()]},
    ]
)
def nested_list_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"one": 1, "two": 2, "three": 3})

    return score


def test_nested_list_metrics() -> None:
    def check_log(log):
        assert len(log.results.scores) == 4
        assert log.results.scores[1].name == "one"
        assert len(log.results.scores[1].metrics.values()) == 2
        m = log.results.scores[1].metrics["nested_list_metric_0"]
        assert m.name == "0"
        assert m.group == "nested_list_metric"

    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        scorer=nested_list_scorer(),
    )

    # normal eval
    log = eval(tasks=task, model="mockllm/model")[0]
    check_log(log)


def test_variance():
    metric = var()
    result = metric(scores=[SampleScore(score=Score(value=i)) for i in range(10)])
    assert round(result, 3) == 9.167
    assert metric([SampleScore(score=Score(value=4))]) == 0.0


def test_stderr():
    metric = stderr()
    se = metric([SampleScore(score=Score(value=i)) for i in range(10)])
    assert round(se, 3) == 0.957


def test_mean_numeric():
    metric = mean()
    result = metric([SampleScore(score=Score(value=i)) for i in range(10)])
    assert result == 4.5


def test_mean_label_vocabulary():
    # Regression: mean() previously used Score.as_float(), which calls
    # float("C") and raises ValueError on the framework's own CORRECT /
    # INCORRECT / PARTIAL / NOANSWER labels -- even though accuracy() (and
    # std/var/stderr) map them via value_to_float(). A scorer emitting these
    # labels with [accuracy(), mean()] attached would crash at metric time.
    # mean() now shares the same value-to-float vocabulary as its siblings.
    metric = mean()
    result = metric(
        [
            SampleScore(score=Score(value="C")),
            SampleScore(score=Score(value="I")),
            SampleScore(score=Score(value="P")),
            SampleScore(score=Score(value="N")),
        ]
    )
    # C=1.0, I=0, P=0.5, N=0 -> mean 0.375
    assert result == 0.375


def test_mean_custom_to_float():
    metric = mean(to_float=value_to_float(correct="win"))
    result = metric(
        [
            SampleScore(score=Score(value="win")),
            SampleScore(score=Score(value="win")),
        ]
    )
    assert result == 1.0


def test_clustered_stderr():
    metric = stderr(cluster="my_cluster")
    se = metric(
        [
            SampleScore(score=Score(value=i), sample_metadata={"my_cluster": i % 4})
            for i in range(20)
        ]
    )
    assert round(se, 3) == 0.645


def test_clustered_stderr_single_cluster():
    # Regression: with a single cluster, cluster_count / (cluster_count - 1)
    # divides by zero. Should return 0.0 (mirroring the non-clustered n < 2
    # guard) rather than NaN/inf.
    metric = stderr(cluster="my_cluster")
    se = metric(
        [
            SampleScore(score=Score(value=v), sample_metadata={"my_cluster": "only"})
            for v in [1.0, 0.0, 1.0]
        ]
    )
    assert se == 0.0


def test_clustered_stderr_matches_pairwise_definition():
    # The clustered variance is defined as sum_i sum_j (s_i - mean)(s_j - mean)
    # within each cluster. Pin the value against that definition, evaluated
    # directly, on a lopsided split so no cluster size is representative.
    values = [float(i % 5) for i in range(200)]
    cluster_of = ["big" if i < 180 else f"small{i}" for i in range(200)]
    scores = [
        SampleScore(
            score=Score(value=v), sample_metadata={"my_cluster": c}, sample_id=str(i)
        )
        for i, (v, c) in enumerate(zip(values, cluster_of))
    ]

    mean_value = sum(values) / len(values)
    clustered_variance = 0.0
    for cluster_id in set(cluster_of):
        deviations = [
            v - mean_value for v, c in zip(values, cluster_of) if c == cluster_id
        ]
        clustered_variance += sum(a * b for a in deviations for b in deviations)
    cluster_count = len(set(cluster_of))
    expected = (clustered_variance * cluster_count / (cluster_count - 1)) ** 0.5 / len(
        scores
    )

    se = stderr(cluster="my_cluster")(scores)
    assert se == pytest.approx(expected, rel=1e-12)


def test_clustered_stderr_nan_cluster_id_raises():
    # Previously NaN identifiers counted toward the finite-cluster correction
    # while matching no per-cluster variance mask, silently corrupting the SE
    # (see the retired preserves-nan-cluster-behavior pin). Cluster
    # partitioning is now shared with ci(), and a float NaN id is treated as
    # missing metadata, matching the dataset NaN-as-missing convention.
    scores = [
        SampleScore(
            score=Score(value=1.0), sample_metadata={"my_cluster": float("nan")}
        )
        for _ in range(50)
    ] + [
        SampleScore(score=Score(value=0.0), sample_metadata={"my_cluster": 0.0})
        for _ in range(50)
    ]

    with pytest.raises(ValueError, match="has no cluster metadata"):
        stderr(cluster="my_cluster")(scores)


def test_clustered_stderr_single_sample_missing_metadata_raises():
    # A single sample without the cluster key is a misconfigured eval, and the
    # ValueError is how that surfaces. Guarding a short score list before
    # validating it would silently return 0.0 instead.
    metric = stderr(cluster="my_cluster")
    with pytest.raises(ValueError, match="has no cluster metadata"):
        metric([SampleScore(score=Score(value=1.0), sample_metadata={})])


def test_grouped_mean_single():
    metric = grouped(mean(), group_key="group")
    result = metric(
        [
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=4), sample_metadata={"group": "A"}),
        ]
    )
    assert result["A"] == 2.0
    assert result["all"] == 2.0


def test_grouped_mean_multiple():
    metric = grouped(mean(), group_key="group")
    result = metric(
        [
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=4), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=2), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value=6), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value=10), sample_metadata={"group": "B"}),
        ]
    )
    assert result["A"] == 2.0
    assert result["B"] == 6.0
    assert result["all"] == 4.0


@pytest.mark.parametrize(
    "metric,expected_keys",
    [
        (grouped(mean(), "group"), ["all", "A", "B"]),
        (grouped(mean(), "group", all=False), ["A", "B"]),
        (grouped(mean(), "group", all_label="overall"), ["overall", "A", "B"]),
    ],
)
def test_grouped_key_order(metric: Metric, expected_keys: list[str]) -> None:
    scores = [
        SampleScore(score=Score(value=1), sample_metadata={"group": group})
        for group in ["B", "A"]
    ]
    result = cast(MetricProtocol, metric)(scores)
    assert isinstance(result, dict)
    assert list(result) == expected_keys


def test_grouped_mean_error():
    metric = grouped(mean(), group_key="group")
    with pytest.raises(ValueError):
        metric(
            [
                SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
                SampleScore(score=Score(value=1)),
                SampleScore(score=Score(value=4), sample_metadata={"group": "A"}),
                SampleScore(score=Score(value=2), sample_metadata={"group": "B"}),
                SampleScore(score=Score(value=6), sample_metadata={"group": "B"}),
                SampleScore(score=Score(value=10), sample_metadata={"group": "B"}),
            ]
        )


def test_grouped_accuracy():
    metric = grouped(accuracy(), group_key="group")
    result = metric(
        [
            SampleScore(score=Score(value="C"), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "B"}),
        ]
    )

    assert result["A"] == 0.25
    assert result["B"] == 0.75
    assert result["all"] == 0.5


def test_grouped_accuracy_groups():
    metric = grouped(accuracy(), group_key="group", all="groups")
    result = metric(
        [
            SampleScore(score=Score(value="I"), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "C"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "C"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "D"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "D"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "D"}),
        ]
    )

    assert result["A"] == 0.0
    assert result["B"] == 0.5
    assert result["C"] == 0.5
    assert result["D"] == 1.0
    assert result["all"] == 0.5


def test_no_all():
    metric = grouped(accuracy(), group_key="group", all=False)
    result = metric(
        [
            SampleScore(score=Score(value="I"), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value="I"), sample_metadata={"group": "C"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "C"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "D"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "D"}),
            SampleScore(score=Score(value="C"), sample_metadata={"group": "D"}),
        ]
    )

    assert all(key in result for key in ["A", "B", "C", "D"])
    assert "all" not in result


def test_grouped_all_label_collision():
    # Regression: when a group's name collides with all_label (default "all"),
    # the per-group metric was silently overwritten by the aggregate. Now this
    # should raise so the user knows to pick a different all_label.
    metric = grouped(accuracy(), group_key="category")
    with pytest.raises(ValueError, match="all_label"):
        metric(
            [
                SampleScore(
                    score=Score(value="C"), sample_metadata={"category": "easy"}
                ),
                SampleScore(
                    score=Score(value="I"), sample_metadata={"category": "all"}
                ),
            ]
        )


def test_custom_all():
    metric = grouped(mean(), group_key="group", all_label="custom_all")
    result = metric(
        [
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=4), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=2), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value=6), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value=10), sample_metadata={"group": "B"}),
        ]
    )
    assert result["A"] == 2.0
    assert result["B"] == 6.0
    assert result["custom_all"] == 4.0


def test_custom_name_template():
    metric = grouped(
        mean(),
        group_key="group",
        name_template="mean_{group_name}",
        all_label="mean_all",
    )
    result = metric(
        [
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=1), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=4), sample_metadata={"group": "A"}),
            SampleScore(score=Score(value=2), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value=6), sample_metadata={"group": "B"}),
            SampleScore(score=Score(value=10), sample_metadata={"group": "B"}),
        ]
    )
    assert result["mean_A"] == 2.0
    assert result["mean_B"] == 6.0
    assert result["mean_all"] == 4.0


_CATEGORY_VALUES = [
    (1, "x"),
    (0, "x"),
    (1, "x"),
    (1, "y"),
    (0, "y"),
    (1, "y"),
    (1, "y"),
]


def _category_scores() -> list[SampleScore]:
    return [
        SampleScore(score=Score(value=v), sample_metadata={"category": c})
        for v, c in _CATEGORY_VALUES
    ]


def _apply(metric: Metric, scores: list[SampleScore]) -> dict[str, float]:
    return cast(dict[str, float], cast(MetricProtocol, metric)(scores))


@pytest.mark.parametrize("interval", [ci(), ci_wilson()], ids=["ci", "ci_wilson"])
def test_grouped_mapping_metric_reports_each_entry(interval: Metric) -> None:
    scores = _category_scores()
    result = _apply(grouped(interval, group_key="category"), scores)

    expected: dict[str, float] = {}
    for name, group in [("x", scores[:3]), ("y", scores[3:]), ("all", scores)]:
        for key, value in _apply(interval, group).items():
            expected[f"{name}-{key}"] = value
    assert result == pytest.approx(expected)


def test_grouped_mapping_metric_with_all_false_and_name_template() -> None:
    result = _apply(
        grouped(
            ci(), group_key="category", all=False, name_template="cat_{group_name}"
        ),
        _category_scores(),
    )
    assert sorted(result) == [
        "cat_x-lower",
        "cat_x-upper",
        "cat_y-lower",
        "cat_y-upper",
    ]


def test_grouped_mapping_metric_rejects_all_groups() -> None:
    with pytest.raises(ValueError, match='all="groups"'):
        _apply(grouped(ci(), group_key="category", all="groups"), _category_scores())


def test_grouped_mapping_metric_in_eval() -> None:
    @scorer(metrics=[grouped(ci(), "category")])
    def value_from_target() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=float(target.text))

        return score

    task = Task(
        dataset=[
            Sample(input=f"q{i}", target=str(v), metadata={"category": c})
            for i, (v, c) in enumerate(_CATEGORY_VALUES)
        ],
        scorer=value_from_target(),
    )
    log = eval(tasks=task, model="mockllm/model")[0]

    assert log.status == "success"
    assert log.results
    metrics = log.results.scores[0].metrics
    expected = _apply(grouped(ci(), "category"), _category_scores())
    assert {name: m.value for name, m in metrics.items()} == pytest.approx(expected)


def test_grouped_mapping_metric_for_dict_scorer_in_eval() -> None:
    @scorer(metrics={"value": [grouped(ci(), "category")]})
    def dict_value_from_target() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value={"value": float(target.text)})

        return score

    task = Task(
        dataset=[
            Sample(input=f"q{i}", target=str(v), metadata={"category": c})
            for i, (v, c) in enumerate(_CATEGORY_VALUES)
        ],
        scorer=dict_value_from_target(),
    )
    log = eval(tasks=task, model="mockllm/model")[0]

    assert log.status == "success"
    assert log.results
    metrics = log.results.scores[0].metrics
    expected = _apply(grouped(ci(), "category"), _category_scores())
    assert {m.name: m.value for m in metrics.values()} == pytest.approx(expected)


def test_grouped_rejects_unreduced_metric() -> None:
    with pytest.raises(ValueError, match='frequency\\(\\).*scores="unreduced"'):
        grouped(frequency(), "category")


def test_grouped_mapping_metric_rejects_duplicate_names() -> None:
    @metric
    def overlapping_keys() -> Metric:
        def compute(scores: list[SampleScore]) -> Value:
            return {"b": 1.0, "a-b": 2.0}

        return compute

    # group "x" with key "a-b" and group "x-a" with key "b" both give "x-a-b"
    scores = [
        SampleScore(score=Score(value=1), sample_metadata={"category": "x"}),
        SampleScore(score=Score(value=1), sample_metadata={"category": "x-a"}),
    ]
    with pytest.raises(ValueError, match="'x-a-b' twice"):
        _apply(grouped(overlapping_keys(), "category", all=False), scores)


def test_grouped_metric_error_names_the_group() -> None:
    # group "b" has a single cluster, which ci_wilson(cluster=...) rejects
    scores = [
        SampleScore(
            score=Score(value=value), sample_metadata={"category": c, "seed": seed}
        )
        for value, c, seed in [(1, "a", 0), (0, "a", 1), (1, "b", 0), (0, "b", 0)]
    ]
    with pytest.raises(
        ValueError, match="samples with category='b': .*at least two clusters"
    ):
        _apply(grouped(ci_wilson(cluster="seed"), "category", all=False), scores)


def test_grouped_mapping_metric_all_unscored_reports_all_key() -> None:
    result = _apply(grouped(ci(), "category"), [])
    assert list(result) == ["all"]
    assert math.isnan(result["all"])


class Metadata(BaseModel, frozen=True):
    name: str
    age: int


def test_sample_score_metadata_as():
    score = SampleScore(
        score=Score(value=1), sample_metadata=Metadata(name="jim", age=42).model_dump()
    )
    metadata = score.sample_metadata_as(Metadata)
    assert metadata is not None
    assert metadata.name == "jim"
    assert metadata.age == 42


def _scorer_info_for_dict_metrics() -> Any:
    from inspect_ai._eval.task.results import ScorerInfo

    return ScorerInfo(name="test_scorer", metrics={"one": [mean()], "two": [mean()]})


def test_dict_metric_unscored_samples_mixed():
    # NaN-at-root samples should be skipped and counted as unscored;
    # metrics computed only over the dict-shaped subset.
    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(score=Score(value={"one": 1, "two": 2}), sample_id=1),
        SampleScore(score=Score(value=float("nan")), sample_id=2),
        SampleScore(score=Score(value={"one": 3, "two": 4}), sample_id=3),
        SampleScore(score=Score.unscored(explanation="no result"), sample_id=4),
    ]

    results = scorers_from_metric_dict(
        scorer_name="test_scorer",
        scorer_info=_scorer_info_for_dict_metrics(),
        sample_scores=sample_scores,
        metrics={"one": [mean()], "two": [mean()]},
    )

    assert len(results) == 2
    by_name = {r.name: r for r in results}
    assert by_name["one"].scored_samples == 2
    assert by_name["one"].unscored_samples == 2
    assert by_name["one"].metrics["mean"].value == 2.0
    assert by_name["two"].scored_samples == 2
    assert by_name["two"].unscored_samples == 2
    assert by_name["two"].metrics["mean"].value == 3.0


def test_dict_metric_first_sample_unscored():
    # Regression: when the FIRST sample is NaN-at-root, the dict-key
    # globbing must still find a dict-shaped sample to read keys from.
    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(score=Score(value=float("nan")), sample_id=1),
        SampleScore(score=Score(value={"one": 5, "two": 6}), sample_id=2),
        SampleScore(score=Score(value={"one": 1, "two": 2}), sample_id=3),
    ]

    # Use a glob pattern to exercise resolve_glob_metric_keys
    results = scorers_from_metric_dict(
        scorer_name="test_scorer",
        scorer_info=_scorer_info_for_dict_metrics(),
        sample_scores=sample_scores,
        metrics={"*": [mean()]},
    )

    assert len(results) == 2
    by_name = {r.name: r for r in results}
    assert by_name["one"].scored_samples == 2
    assert by_name["one"].unscored_samples == 1
    assert by_name["one"].metrics["mean"].value == 3.0
    assert by_name["two"].scored_samples == 2
    assert by_name["two"].unscored_samples == 1
    assert by_name["two"].metrics["mean"].value == 4.0


def test_dict_metric_literal_key_missing_from_all_samples_raises():
    # Regression: a literal metric key that no score has (e.g. a typo) was
    # dropped while resolving glob keys, so its metrics silently vanished.
    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(score=Score(value={"correct": 1.0}), sample_id=1),
        SampleScore(score=Score(value={"correct": 0.0}), sample_id=2),
    ]

    with pytest.raises(TypeError, match="key 'corect' isn't present"):
        scorers_from_metric_dict(
            scorer_name="test_scorer",
            scorer_info=_scorer_info_for_dict_metrics(),
            sample_scores=sample_scores,
            metrics={"correct": [mean()], "corect": [mean()]},
        )


def test_dict_metric_literal_key_missing_from_first_sample_raises():
    # Keys are resolved against the first dict-valued score only, so a key
    # missing from it but present later was also dropped.
    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(score=Score(value={"one": 1}), sample_id=1),
        SampleScore(score=Score(value={"one": 3, "two": 2}), sample_id=2),
    ]

    with pytest.raises(TypeError, match="key 'two' isn't present"):
        scorers_from_metric_dict(
            scorer_name="test_scorer",
            scorer_info=_scorer_info_for_dict_metrics(),
            sample_scores=sample_scores,
            metrics={"one": [mean()], "two": [mean()]},
        )


def test_dict_metric_glob_key_matching_nothing_is_ignored():
    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(score=Score(value={"basic": 1.0}), sample_id=1),
        SampleScore(score=Score(value={"basic": 0.0}), sample_id=2),
    ]

    results = scorers_from_metric_dict(
        scorer_name="test_scorer",
        scorer_info=_scorer_info_for_dict_metrics(),
        sample_scores=sample_scores,
        metrics={"*": [mean()], "fancy_*": [accuracy()]},
    )

    assert [r.name for r in results] == ["basic"]
    assert results[0].metrics["mean"].value == 0.5


def test_dict_metric_all_samples_unscored():
    # When every sample is NaN-at-root, no key-globbing happens, every
    # metric value is NaN, and unscored_samples equals the sample count.
    import math

    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(score=Score.unscored(), sample_id=1),
        SampleScore(score=Score.unscored(), sample_id=2),
        SampleScore(score=Score.unscored(), sample_id=3),
    ]

    # Pass literal (non-glob) keys so resolution is unambiguous.
    results = scorers_from_metric_dict(
        scorer_name="test_scorer",
        scorer_info=_scorer_info_for_dict_metrics(),
        sample_scores=sample_scores,
        metrics={"one": [mean()], "two": [mean()]},
    )

    assert len(results) == 2
    for r in results:
        assert r.scored_samples == 0
        assert r.unscored_samples == 3
        assert math.isnan(r.metrics["mean"].value)


def test_dict_metric_same_metric_with_other_params():
    # Variants of a metric with other params are all computed; a metric with
    # the same name and params (from "*" or repeated in a list) is computed once.
    from inspect_ai._eval.task.results import scorers_from_metric_dict

    sample_scores = [
        SampleScore(
            score=Score(value={"one": 1}), sample_id=1, sample_metadata={"group": "a"}
        ),
        SampleScore(
            score=Score(value={"one": 0}), sample_id=2, sample_metadata={"group": "b"}
        ),
    ]

    results = scorers_from_metric_dict(
        scorer_name="test_scorer",
        scorer_info=_scorer_info_for_dict_metrics(),
        sample_scores=sample_scores,
        metrics={
            "*": [stderr(), grouped(mean(), "group")],
            "one": [
                stderr(),
                stderr(cluster="group"),
                stderr(cluster="group"),
                grouped(mean(), "group"),
                grouped(stderr(), "group"),
                nested_list_metric(),
                nested_list_metric(correct="I"),
            ],
        },
    )

    metrics = results[0].metrics
    assert list(metrics) == [
        "stderr",
        "grouped_all",
        "grouped_a",
        "grouped_b",
        "stderr2",
        "grouped_all2",
        "grouped_a2",
        "grouped_b2",
        "nested_list_metric_0",
        "nested_list_metric_1",
        "nested_list_metric_02",
        "nested_list_metric_12",
    ]
    assert metrics["stderr2"].params == {"cluster": "group"}
    assert metrics["grouped_a2"].params["metric"]["name"] == "stderr"
    assert metrics["nested_list_metric_12"].params == {"correct": "I"}


def test_aggregate_mean():
    metric = aggregate("element_acc", agg=mean())
    result = metric(
        [
            SampleScore(score=Score(value={"element_acc": 1, "action_f1": 0.5})),
            SampleScore(score=Score(value={"element_acc": 1, "action_f1": 0.6})),
            SampleScore(score=Score(value={"element_acc": 4, "action_f1": 0.7})),
        ]
    )
    assert result == 2.0


def test_aggregate_selects_key():
    # Different keys over the same scores should give different aggregates.
    scores = [
        SampleScore(score=Score(value={"a": 1, "b": 10})),
        SampleScore(score=Score(value={"a": 3, "b": 30})),
    ]
    assert aggregate("a", agg=mean())(scores) == 2.0
    assert aggregate("b", agg=mean())(scores) == 20.0


def test_aggregate_stderr_composes():
    # stderr() should work as the inner aggregator.
    se = aggregate("x", agg=stderr())(
        [SampleScore(score=Score(value={"x": i, "y": -i})) for i in range(20)]
    )
    expected = stderr()([SampleScore(score=Score(value=i)) for i in range(20)])
    assert se == expected


def test_aggregate_missing_key_error_by_default():
    metric = aggregate("element_acc", agg=mean())
    with pytest.raises(ValueError, match="is missing"):
        metric(
            [
                SampleScore(score=Score(value={"element_acc": 1})),
                SampleScore(score=Score(value={"action_f1": 0.5})),
            ]
        )


def test_aggregate_missing_key_skip():
    metric = aggregate("element_acc", agg=mean(), on_missing="skip")
    result = metric(
        [
            SampleScore(score=Score(value={"element_acc": 1})),
            SampleScore(score=Score(value={"action_f1": 0.5})),  # skipped
            SampleScore(score=Score(value={"element_acc": 3})),
        ]
    )
    assert result == 2.0


def test_aggregate_missing_key_zero():
    metric = aggregate("element_acc", agg=mean(), on_missing="zero")
    result = metric(
        [
            SampleScore(score=Score(value={"element_acc": 3})),
            SampleScore(score=Score(value={"action_f1": 0.5})),  # treated as 0.0
            SampleScore(score=Score(value={"element_acc": 3})),
        ]
    )
    assert result == 2.0


def test_aggregate_non_dict_value_raises():
    metric = aggregate("element_acc", agg=mean())
    with pytest.raises(ValueError, match="non-dict"):
        metric(
            [
                SampleScore(score=Score(value={"element_acc": 1})),
                SampleScore(score=Score(value=1.0)),  # scalar, not a dict
            ]
        )


def test_aggregate_explicit_to_float_applied():
    # An explicit to_float lets string grades flow into mean() (which expects
    # numerics). value_to_float maps "C"->1.0 and "I"->0.0.
    result = aggregate("verdict", agg=mean(), to_float=value_to_float())(
        [
            SampleScore(score=Score(value={"verdict": "C"})),
            SampleScore(score=Score(value={"verdict": "I"})),
            SampleScore(score=Score(value={"verdict": "C"})),
            SampleScore(score=Score(value={"verdict": "C"})),
        ]
    )
    assert result == 0.75


def test_aggregate_passthrough_respects_inner_to_float():
    # With the default to_float=None, the raw value passes straight through to
    # the inner metric, so the inner metric's OWN converter applies. Here a
    # custom value_to_float on accuracy() maps "pass"->1.0 / "fail"->0.0;
    # aggregate must not pre-convert and bypass it.
    inner = accuracy(to_float=value_to_float(correct="pass", incorrect="fail"))
    result = aggregate("verdict", agg=inner)(
        [
            SampleScore(score=Score(value={"verdict": "pass"})),
            SampleScore(score=Score(value={"verdict": "fail"})),
            SampleScore(score=Score(value={"verdict": "pass"})),
            SampleScore(score=Score(value={"verdict": "pass"})),
        ]
    )
    assert result == 0.75


def test_aggregate_none_value_treated_as_missing_error():
    # A present-but-None value is treated the same as a missing key
    # (matches inspect_evals.utils.metrics.mean_of).
    metric = aggregate("element_acc", agg=mean())
    with pytest.raises(ValueError, match="is None"):
        metric(
            [
                SampleScore(score=Score(value={"element_acc": 1})),
                SampleScore(score=Score(value={"element_acc": None})),
            ]
        )


def test_aggregate_none_value_treated_as_missing_skip():
    result = aggregate("element_acc", agg=mean(), on_missing="skip")(
        [
            SampleScore(score=Score(value={"element_acc": 1})),
            SampleScore(score=Score(value={"element_acc": None})),  # skipped
            SampleScore(score=Score(value={"element_acc": 3})),
        ]
    )
    assert result == 2.0


def test_aggregate_none_value_treated_as_missing_zero():
    result = aggregate("element_acc", agg=mean(), on_missing="zero")(
        [
            SampleScore(score=Score(value={"element_acc": 3})),
            SampleScore(score=Score(value={"element_acc": None})),  # treated as 0.0
            SampleScore(score=Score(value={"element_acc": 3})),
        ]
    )
    assert result == 2.0


def test_aggregate_all_skipped_returns_nan():
    # When skip filters every sample, return NaN rather than calling agg([])
    # (which most built-in metrics raise on).
    result = aggregate("element_acc", agg=mean(), on_missing="skip")(
        [
            SampleScore(score=Score(value={"action_f1": 0.5})),
            SampleScore(score=Score(value={"action_f1": 0.6})),
        ]
    )
    assert isinstance(result, float) and math.isnan(result)


def test_aggregate_skips_nan_values():
    # A per-key NaN is unscored: skipped regardless of on_missing (which is
    # at its "error" default here), so the aggregate is the mean of the
    # non-NaN values rather than NaN. Matches dict-metric expansion.
    result = aggregate("x", agg=mean())(
        [
            SampleScore(score=Score(value={"x": 1})),
            SampleScore(score=Score(value={"x": float("nan")})),
            SampleScore(score=Score(value={"x": 3})),
        ]
    )
    assert result == 2.0


def test_aggregate_all_nan_returns_nan():
    result = aggregate("x", agg=mean())(
        [
            SampleScore(score=Score(value={"x": float("nan")})),
            SampleScore(score=Score(value={"x": float("nan")})),
        ]
    )
    assert isinstance(result, float) and math.isnan(result)


def test_aggregate_nan_skipped_under_zero():
    # NaN is distinct from a missing key: even with on_missing="zero" a NaN
    # value is skipped (not coerced to 0.0), so it doesn't drag the mean down.
    result = aggregate("x", agg=mean(), on_missing="zero")(
        [
            SampleScore(score=Score(value={"x": 2})),
            SampleScore(score=Score(value={"x": float("nan")})),
        ]
    )
    assert result == 2.0


def test_aggregate_skips_unscored_samples():
    # Score.unscored() (NaN-at-root sentinel) is skipped regardless of on_missing
    result = aggregate("x", agg=mean())(
        [
            SampleScore(score=Score(value={"x": 1}), sample_id=1),
            SampleScore(score=Score.unscored(), sample_id=2),
            SampleScore(score=Score(value={"x": 3}), sample_id=3),
        ]
    )
    assert result == 2.0


def test_aggregate_all_unscored_returns_nan():
    result = aggregate("x", agg=mean())(
        [
            SampleScore(score=Score.unscored(), sample_id=1),
            SampleScore(score=Score.unscored(), sample_id=2),
        ]
    )
    assert isinstance(result, float) and math.isnan(result)


def test_aggregate_invalid_on_missing_raises():
    # Invalid on_missing must fail at construction, not silently behave like
    # "zero" only when a key happens to be missing.
    with pytest.raises(ValueError, match="invalid on_missing"):
        aggregate("x", agg=mean(), on_missing="skpi")


def test_metrics_return_zero_for_empty_scores() -> None:
    # Every built-in numeric metric must handle an empty score list by
    # returning 0.0 rather than nan (with numpy empty-slice warnings). See the
    # empty-input guards documented in accuracy()/std()/var().
    from inspect_ai.scorer import (
        accuracy,
        bootstrap_stderr,
        mean,
        std,
        stderr,
        var,
    )

    for metric_fn in (
        accuracy(),
        mean(),
        var(),
        std(),
        stderr(),
        stderr(cluster="cluster_id"),
        bootstrap_stderr(),
    ):
        assert metric_fn([]) == 0.0


def test_score_reason_field() -> None:
    # reason is optional, open (custom strings allowed), and round-trips
    score_default = Score(value=1)
    assert score_default.reason is None

    score_vocab = Score(value="I", reason="invalid_response_format")
    assert score_vocab.reason == "invalid_response_format"

    score_custom = Score(value=1, reason="sandbox_flake")
    reloaded = Score.model_validate(score_custom.model_dump())
    assert reloaded.reason == "sandbox_flake"


def test_unscored_with_reason() -> None:
    import math as _math

    score = Score.unscored(
        reason="grader_failed",
        answer="the answer",
        explanation="Grader did not return a parseable verdict.",
    )
    assert isinstance(score.value, float) and _math.isnan(score.value)
    assert score.reason == "grader_failed"
    assert score.answer == "the answer"


def test_score_reason_exported() -> None:
    from inspect_ai.scorer import ScoreReason  # noqa: F401


def test_unscored_reason_metadata_lifted_to_reason() -> None:
    # logs written by 0.3.245+ (#4048) carry metadata["unscored_reason"]
    data = {
        "value": float("nan"),
        "metadata": {"unscored_reason": "grade_parse_failure", "grading": []},
    }
    score = Score.model_validate(data)
    assert score.reason == "grade_parse_failure"
    # the metadata key stays in place so round-tripped logs don't differ
    assert score.metadata is not None
    assert score.metadata["unscored_reason"] == "grade_parse_failure"


def test_explicit_reason_not_overridden_by_metadata() -> None:
    data = {
        "value": float("nan"),
        "reason": "grader_failed",
        "metadata": {"unscored_reason": "grade_parse_failure"},
    }
    score = Score.model_validate(data)
    assert score.reason == "grader_failed"


def test_author_reason_metadata_not_lifted() -> None:
    # metadata["reason"] is author namespace with author-defined semantics
    data = {"value": 0, "metadata": {"reason": "timeout"}}
    score = Score.model_validate(data)
    assert score.reason is None


def test_grouped_metric_empty_scores() -> None:
    # #5150: the degenerate shape for empty scores is the aggregate key with a
    # NaN value (no data), never a fabricated 0.0 that reads as a measured zero.
    metric_samples = grouped(mean(), group_key="group", all="samples")
    assert math.isnan(cast(dict[str, float], metric_samples([]))["all"])

    metric_groups = grouped(mean(), group_key="group", all="groups")
    assert math.isnan(cast(dict[str, float], metric_groups([]))["all"])


# --- ci() confidence-interval metric ----------------------------------------


def test_t_inv_cdf_known_values():
    # references: scipy.stats.t.ppf(0.975, df) computed externally
    known = {
        1: 12.706204736432095,
        2: 4.302652729911275,
        4: 2.7764451051977987,
        9: 2.2621571627409915,
        10: 2.2281388519649385,
        30: 2.0422724563012373,
        1000: 1.9623390808264078,
    }
    for df, expected in known.items():
        assert _t_inv_cdf(0.975, df) == pytest.approx(expected, rel=1e-9)
    # symmetry and median
    assert _t_inv_cdf(0.025, 5) == pytest.approx(-_t_inv_cdf(0.975, 5), rel=1e-12)
    assert _t_inv_cdf(0.5, 7) == 0.0


def test_ci_t_matches_mean_plus_t_stderr():
    scores = [SampleScore(score=Score(value=i)) for i in range(10)]
    se = stderr()(scores)
    interval = ci()(scores)  # default: 95% t interval, df = 9
    t_crit = _t_inv_cdf(0.975, 9)
    mean = 4.5
    assert interval["lower"] == pytest.approx(mean - t_crit * se)
    assert interval["upper"] == pytest.approx(mean + t_crit * se)


def test_ci_small_sample_wider_than_normal():
    # the whole point of the t critical value: for n = 3 the interval must be
    # substantially wider than the z-based normal approximation
    scores = [SampleScore(score=Score(value=v)) for v in (0.0, 0.5, 1.0)]
    se = stderr()(scores)
    interval = ci()(scores)
    z_95 = 1.959963984540054
    assert interval["upper"] - interval["lower"] > 2 * (z_95 * se) * 1.5


def test_ci_level_widens_interval():
    scores = [SampleScore(score=Score(value=i)) for i in range(20)]
    narrow = ci(level=0.80)(scores)
    wide = ci(level=0.99)(scores)
    assert (wide["upper"] - wide["lower"]) > (narrow["upper"] - narrow["lower"])


def test_ci_invalid_level_raises():
    with pytest.raises(ValueError):
        ci(level=1.5)
    with pytest.raises(ValueError):
        ci(level=0.0)


def test_ci_small_sample_collapses_to_point():
    assert ci()([SampleScore(score=Score(value=3.0))]) == {"lower": 3.0, "upper": 3.0}
    assert ci()([]) == {"lower": 0.0, "upper": 0.0}


def test_ci_bootstrap_brackets_mean():
    scores = [SampleScore(score=Score(value=i)) for i in range(50)]
    interval = ci(method="bootstrap", num_samples=2000)(scores)
    assert interval["lower"] < 24.5 < interval["upper"]
    assert interval["lower"] < interval["upper"]


def test_ci_bootstrap_close_to_t():
    scores = [SampleScore(score=Score(value=i)) for i in range(100)]
    analytic = ci()(scores)
    boot = ci(method="bootstrap", num_samples=4000)(scores)
    # both estimate the same interval; bounds should be close
    assert boot["lower"] == pytest.approx(analytic["lower"], abs=1.5)
    assert boot["upper"] == pytest.approx(analytic["upper"], abs=1.5)


def test_ci_unknown_method_raises():
    # invalid method fails at construction, not first use, so it can't be
    # masked by empty/singleton inputs
    with pytest.raises(ValueError):
        ci(method="nope")


def test_ci_short_sample_still_validates_cluster():
    # the < 2 short-circuit must not hide a misconfigured cluster key
    # (mirrors the stderr(cluster=...) short-input regression)
    with pytest.raises(ValueError):
        ci(cluster="c")([SampleScore(score=Score(value=1))])
    # a valid singleton still collapses to the point interval
    single = [SampleScore(score=Score(value=3.0), sample_metadata={"c": "a"})]
    assert ci(cluster="c")(single) == {"lower": 3.0, "upper": 3.0}


def test_cluster_nan_id_treated_as_missing():
    # float NaN metadata means "missing" (dataset convention): raise rather
    # than silently forming NaN clusters with ambiguous equality semantics
    scores = [
        SampleScore(score=Score(value=1), sample_metadata={"c": "a"}),
        SampleScore(score=Score(value=0), sample_metadata={"c": float("nan")}),
    ]
    with pytest.raises(ValueError):
        ci(cluster="c")(scores)
    with pytest.raises(ValueError):
        stderr(cluster="c")(scores)
    none_scores = [
        SampleScore(score=Score(value=1), sample_metadata={"c": None}),
        SampleScore(score=Score(value=0), sample_metadata={"c": "a"}),
    ]
    with pytest.raises(ValueError):
        ci(cluster="c")(none_scores)


def test_ci_clustered_t_uses_clustered_stderr_and_df():
    scores = [
        SampleScore(score=Score(value=i), sample_metadata={"my_cluster": i % 4})
        for i in range(20)
    ]
    se = stderr(cluster="my_cluster")(scores)
    interval = ci(cluster="my_cluster")(scores)
    t_crit = _t_inv_cdf(0.975, 3)  # 4 clusters -> df = 3
    mean = 9.5
    assert interval["lower"] == pytest.approx(mean - t_crit * se)
    assert interval["upper"] == pytest.approx(mean + t_crit * se)


def test_ci_clustered_bootstrap_runs():
    scores = [
        SampleScore(score=Score(value=i % 3), sample_metadata={"c": i % 5})
        for i in range(40)
    ]
    interval = ci(method="bootstrap", cluster="c", num_samples=500)(scores)
    assert interval["lower"] <= interval["upper"]


def _bootstrap_scores() -> list[SampleScore]:
    return [
        SampleScore(
            score=Score(value=float((i * 13) % 37) / 7),
            sample_id=i,
            sample_metadata={"c": i % 5},
        )
        for i in range(37)
    ]


def _seeded_bootstrap_metrics(seed: int) -> dict[str, MetricProtocol]:
    metrics = {
        "bootstrap_stderr": bootstrap_stderr(num_samples=200, seed=seed),
        "ci": ci(method="bootstrap", num_samples=200, seed=seed),
        "ci_cluster": ci(method="bootstrap", cluster="c", num_samples=200, seed=seed),
    }
    return {name: cast(MetricProtocol, m) for name, m in metrics.items()}


def test_seeded_bootstrap_ignores_global_rng_state() -> None:
    import numpy as np

    scores = _bootstrap_scores()
    for name, metric_fn in _seeded_bootstrap_metrics(seed=42).items():
        np.random.seed(1)
        first = metric_fn(scores)
        np.random.seed(2)
        state_before = np.random.get_state(legacy=False)
        second = metric_fn(scores)
        state_after = np.random.get_state(legacy=False)
        assert first == second, name
        # a seeded metric must not consume the global state either
        key_before = state_before["state"].pop("key")
        key_after = state_after["state"].pop("key")
        assert np.array_equal(key_before, key_after), name
        assert state_before == state_after, name


def test_seeded_bootstrap_ignores_score_order() -> None:
    import random

    scores = _bootstrap_scores()
    shuffled = list(scores)
    random.Random(7).shuffle(shuffled)
    # put a different cluster first so the cluster partition order changes too
    while shuffled[0].sample_metadata == scores[0].sample_metadata:
        shuffled.append(shuffled.pop(0))
    for name, metric_fn in _seeded_bootstrap_metrics(seed=42).items():
        assert metric_fn(scores) == metric_fn(shuffled), name


def test_seeded_bootstrap_depends_on_seed() -> None:
    scores = _bootstrap_scores()
    a = _seeded_bootstrap_metrics(seed=1)
    b = _seeded_bootstrap_metrics(seed=2)
    for name in a:
        assert a[name](scores) != b[name](scores), name


def test_unseeded_bootstrap_matches_global_rng_draws() -> None:
    # seed=None keeps drawing from NumPy's global state, so results under a
    # given global seed are unchanged from earlier releases
    import numpy as np

    scores = _bootstrap_scores()
    values = [cast(float, s.score.value) for s in scores]

    np.random.seed(0)
    expected = float(
        np.std([np.mean(np.random.choice(values, len(values))) for _ in range(200)])
    )
    np.random.seed(0)
    unseeded = cast(MetricProtocol, bootstrap_stderr(num_samples=200))
    assert unseeded(scores) == expected


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_seeded_bootstrap_recompute_after_reload(tmp_path, log_format: str) -> None:
    import numpy as np

    from inspect_ai.log import read_eval_log, recompute_metrics, write_eval_log

    @scorer(
        metrics=[
            bootstrap_stderr(num_samples=200, seed=42),
            ci(method="bootstrap", num_samples=200, seed=42),
            ci(method="bootstrap", cluster="c", num_samples=200, seed=42),
        ]
    )
    def fixed_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=float((int(state.sample_id) * 13) % 37) / 7)

        return score

    task = Task(
        dataset=[
            Sample(id=i, input="q", target="a", metadata={"c": i % 5})
            for i in range(1, 38)
        ],
        scorer=fixed_scorer(),
    )
    log = eval(tasks=task, model="mockllm/model", log_dir=str(tmp_path))[0]
    assert log.status == "success" and log.results is not None
    expected = [s.model_dump() for s in log.results.scores]

    path = tmp_path / f"saved.{log_format}"
    write_eval_log(log, path)
    reloaded = read_eval_log(str(path))
    assert reloaded.results is not None
    for metric_result in reloaded.results.scores[0].metrics.values():
        assert metric_result.params.get("seed") == 42

    for noise in (11, 93):
        np.random.seed(noise)
        recompute_metrics(reloaded)
        assert [s.model_dump() for s in reloaded.results.scores] == expected


def test_ci_clustered_missing_metadata_raises():
    with pytest.raises(ValueError):
        ci(cluster="c")(
            [SampleScore(score=Score(value=1)), SampleScore(score=Score(value=0))]
        )


def test_t_inv_cdf_extreme_tails():
    # closed forms give implementation-independent references that stress the
    # continued fraction where it matters most (heavy tails, small df):
    # df=1 (Cauchy): t_p = tan(pi * (p - 1/2))
    # df=2: t_p = a * sqrt(2 / (1 - a^2)) with a = 2p - 1
    for p_val in (0.999, 0.9995, 0.9999):
        assert _t_inv_cdf(p_val, 1) == pytest.approx(
            math.tan(math.pi * (p_val - 0.5)), rel=1e-9
        )
        a = 2.0 * p_val - 1.0
        assert _t_inv_cdf(p_val, 2) == pytest.approx(
            a * math.sqrt(2.0 / (1.0 - a * a)), rel=1e-9
        )
    # deep lower tail directly (not via the symmetry shortcut's own path)
    assert _t_inv_cdf(0.0005, 1) == pytest.approx(
        math.tan(math.pi * (0.0005 - 0.5)), rel=1e-9
    )


def test_ci_metric_end_to_end():
    # ci() returns a Mapping, the road-less-traveled for metrics: verify the
    # dict value flattens into per-key EvalMetric entries in a real eval log
    from inspect_ai.scorer import scorer

    @scorer(metrics=[ci()])
    def input_value_scorer():
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=float(state.input_text))

        return score

    task = Task(
        dataset=[Sample(input=str(v), target="-") for v in (0, 0, 1, 1)],
        scorer=input_value_scorer(),
    )
    log = eval(task, model="mockllm/model", display="none")[0]

    assert log.results is not None
    metrics = log.results.scores[0].metrics
    assert set(metrics) >= {"lower", "upper"}
    assert metrics["lower"].group == "ci"
    assert metrics["upper"].group == "ci"

    # values [0, 0, 1, 1]: mean 0.5, se = std(ddof=1)/sqrt(4), df = 3
    se = 0.5773502691896258 / 2.0
    half_width = _t_inv_cdf(0.975, 3) * se
    assert metrics["lower"].value == pytest.approx(0.5 - half_width, rel=1e-9)
    assert metrics["upper"].value == pytest.approx(0.5 + half_width, rel=1e-9)


# --- ci_wilson() binomial-proportion confidence interval --------------------


Z_975 = 1.959963984540054  # scipy.stats.norm.ppf(0.975), for test-side references


def binary_scores(successes: int, n: int) -> list[SampleScore]:
    return [
        SampleScore(score=Score(value=1.0 if i < successes else 0.0)) for i in range(n)
    ]


def wilson_reference(p_hat: float, n: float, z: float) -> tuple[float, float]:
    """Test-side closed-form Wilson interval for cross-checking."""
    denom = 1.0 + z * z / n
    center = (p_hat + z * z / (2.0 * n)) / denom
    half_width = (
        z * math.sqrt(p_hat * (1.0 - p_hat) / n + z * z / (4.0 * n * n)) / denom
    )
    return center - half_width, center + half_width


def test_ci_wilson_reference_values():
    # references: scipy.stats.binomtest(k, n).proportion_ci(level, "wilson")
    # computed externally
    known = [
        (8, 10, 0.95, 0.4901624715366418, 0.9433178485456248),
        (0, 20, 0.95, 0.0, 0.16112515805281935),
        (20, 20, 0.95, 0.8388748419471808, 1.0),
        (5, 50, 0.90, 0.04952903447744518, 0.1915375141515709),
        (5, 50, 0.99, 0.03399088377841833, 0.2597307895956841),
        (49, 100, 0.95, 0.3942199893044114, 0.5865198806597284),
    ]
    for successes, n, level, lower, upper in known:
        interval = ci_wilson(level=level)(binary_scores(successes, n))
        assert interval["lower"] == pytest.approx(lower, rel=1e-9), (successes, n)
        assert interval["upper"] == pytest.approx(upper, rel=1e-9), (successes, n)


def test_ci_wilson_symmetric_at_half():
    interval = ci_wilson()(binary_scores(10, 20))
    assert interval["lower"] == pytest.approx(1.0 - interval["upper"], rel=1e-12)


def test_ci_wilson_bounded_where_t_overshoots():
    # 19/20 correct: the t interval's upper bound exceeds 1.0; Wilson must not
    scores = binary_scores(19, 20)
    t_interval = ci()(scores)
    wilson_interval = ci_wilson()(scores)
    assert t_interval["upper"] > 1.0
    assert wilson_interval["upper"] <= 1.0
    assert 0.0 <= wilson_interval["lower"] < wilson_interval["upper"]


def test_ci_wilson_level_widens_interval():
    narrow = ci_wilson(level=0.80)(binary_scores(15, 30))
    wide = ci_wilson(level=0.99)(binary_scores(15, 30))
    assert (wide["upper"] - wide["lower"]) > (narrow["upper"] - narrow["lower"])


def test_ci_wilson_invalid_level_raises():
    with pytest.raises(ValueError):
        ci_wilson(level=0.0)
    with pytest.raises(ValueError):
        ci_wilson(level=1.5)


def test_ci_wilson_out_of_range_value_raises():
    with pytest.raises(ValueError, match="0 and 1"):
        ci_wilson()([SampleScore(score=Score(value=2.0))])
    with pytest.raises(ValueError, match="0 and 1"):
        ci_wilson()(
            [SampleScore(score=Score(value=0.0)), SampleScore(score=Score(value=-0.5))]
        )


def test_ci_wilson_tolerates_graded_values():
    # values in [0, 1] that are not 0/1 (e.g. PARTIAL -> 0.5) are accepted;
    # the interval treats the mean as a proportion (conservative)
    scores = [SampleScore(score=Score(value=v)) for v in (0.0, 0.5, 0.5, 1.0)]
    interval = ci_wilson()(scores)
    assert 0.0 <= interval["lower"] < 0.5 < interval["upper"] <= 1.0


def test_ci_wilson_empty_and_singleton():
    assert ci_wilson()([]) == {"lower": 0.0, "upper": 0.0}
    # unlike t/bootstrap, Wilson is well-defined at n=1: reference from
    # scipy binomtest(1, 1).proportion_ci(0.95, "wilson")
    interval = ci_wilson()(binary_scores(1, 1))
    assert interval["lower"] == pytest.approx(0.20654931437723745, rel=1e-9)
    assert interval["upper"] == pytest.approx(1.0)


def test_ci_wilson_extreme_level_does_not_round_to_one():
    # the largest float below 1.0 passes 0 < level < 1 but makes
    # 1 - (1 - level)/2 round to exactly 1.0; the z computation must use the
    # lower tail so inv_cdf never sees 1.0
    level = math.nextafter(1.0, 0.0)
    interval = ci_wilson(level=level)(binary_scores(5, 10))
    assert 0.0 <= interval["lower"] < interval["upper"] <= 1.0
    # clustered path (t critical value) must not crash either
    scores = [
        SampleScore(score=Score(value=float(i % 2)), sample_metadata={"c": i % 4})
        for i in range(16)
    ]
    interval = ci_wilson(level=level, cluster="c")(scores)
    assert 0.0 <= interval["lower"] <= interval["upper"] <= 1.0


def test_ci_wilson_clustered_widens_with_positive_icc():
    # perfectly correlated clusters: strong design effect, interval must be
    # wider than the unclustered one and match the Korn-Graubard construction
    # (n_eff = p(1-p) / clustered_var, t critical value with clusters - 1 df)
    # computed from the (public) clustered stderr
    scores = [
        SampleScore(score=Score(value=float(c % 2)), sample_metadata={"c": c})
        for c in range(6)
        for _ in range(4)
    ]
    unclustered = ci_wilson()(scores)
    clustered = ci_wilson(cluster="c")(scores)
    assert (clustered["upper"] - clustered["lower"]) > (
        unclustered["upper"] - unclustered["lower"]
    )

    p_hat = 0.5
    n_eff = p_hat * (1.0 - p_hat) / stderr(cluster="c")(scores) ** 2
    t_crit = _t_inv_cdf(0.975, 5)  # 6 clusters -> df = 5
    lower, upper = wilson_reference(p_hat, n_eff, t_crit)
    assert clustered["lower"] == pytest.approx(lower, rel=1e-9)
    assert clustered["upper"] == pytest.approx(upper, rel=1e-9)


def test_ci_wilson_perfectly_correlated_pair_of_clusters():
    # two clusters [0, 0] and [1, 1]: each perfectly-correlated cluster is one
    # effective observation, so n_eff must be exactly 1 (not 4/3, the artifact
    # of a dof-inconsistent design-effect reference)
    scores = [
        SampleScore(score=Score(value=v), sample_metadata={"c": c})
        for c, v in (("a", 0.0), ("a", 0.0), ("b", 1.0), ("b", 1.0))
    ]
    interval = ci_wilson(cluster="c")(scores)
    lower, upper = wilson_reference(0.5, 1.0, _t_inv_cdf(0.975, 1))
    assert interval["lower"] == pytest.approx(lower, rel=1e-9)
    assert interval["upper"] == pytest.approx(upper, rel=1e-9)


def test_ci_wilson_singleton_clusters_slightly_conservative():
    # one sample per cluster: the finite-cluster-corrected variance gives
    # n_eff = n - 1 (mildly conservative), with t on n - 1 df
    scores = [
        SampleScore(score=Score(value=float(i % 2)), sample_metadata={"c": i})
        for i in range(4)
    ]
    clustered = ci_wilson(cluster="c")(scores)
    unclustered = ci_wilson()(scores)
    assert (clustered["upper"] - clustered["lower"]) > (
        unclustered["upper"] - unclustered["lower"]
    )
    lower, upper = wilson_reference(0.5, 3.0, _t_inv_cdf(0.975, 3))
    assert clustered["lower"] == pytest.approx(lower, rel=1e-9)
    assert clustered["upper"] == pytest.approx(upper, rel=1e-9)


def test_ci_wilson_clustered_n_eff_capped_at_n():
    # negative intra-cluster correlation with strictly positive clustered
    # variance: p(1-p)/clustered_var exceeds n, so n_eff is capped at n
    # (only the t critical value differs from the unclustered interval)
    scores = [
        SampleScore(score=Score(value=float(i % 2)), sample_metadata={"c": i // 2})
        for i in range(16)
    ] + [
        SampleScore(score=Score(value=1.0), sample_metadata={"c": "x"}),
        SampleScore(score=Score(value=0.0), sample_metadata={"c": "y"}),
    ]
    n = len(scores)
    p_hat = 0.5
    clustered_var = stderr(cluster="c")(scores) ** 2
    assert p_hat * (1.0 - p_hat) / clustered_var > n  # must actually hit the cap
    clustered = ci_wilson(cluster="c")(scores)
    lower, upper = wilson_reference(p_hat, float(n), _t_inv_cdf(0.975, 9))
    assert clustered["lower"] == pytest.approx(lower, rel=1e-9)
    assert clustered["upper"] == pytest.approx(upper, rel=1e-9)


def test_ci_wilson_zero_clustered_variance_falls_back():
    # perfectly cancelling clusters make the clustered variance exactly 0
    # (n_eff would be infinite): fall back to the unadjusted sample size,
    # keeping the clusters - 1 df critical value
    scores = [
        SampleScore(score=Score(value=float(i % 2)), sample_metadata={"c": i // 2})
        for i in range(20)
    ]
    clustered = ci_wilson(cluster="c")(scores)
    lower, upper = wilson_reference(0.5, 20.0, _t_inv_cdf(0.975, 9))
    assert clustered["lower"] == pytest.approx(lower, rel=1e-9)
    assert clustered["upper"] == pytest.approx(upper, rel=1e-9)


def test_ci_wilson_clustered_degenerate_proportion_falls_back():
    # p_hat of 0 or 1 makes the design effect 0/0: fall back to the
    # unadjusted n, keeping the clusters - 1 df critical value
    scores = [
        SampleScore(score=Score(value=1.0), sample_metadata={"c": i // 5})
        for i in range(20)
    ]
    clustered = ci_wilson(cluster="c")(scores)
    lower, upper = wilson_reference(1.0, 20.0, _t_inv_cdf(0.975, 3))
    assert clustered["lower"] == pytest.approx(lower, rel=1e-9)
    assert clustered["upper"] == pytest.approx(1.0)


def test_ci_wilson_fewer_than_two_clusters_raises():
    # cluster variance is unestimable from a single cluster (or none): raise
    # rather than silently reporting the unclustered interval
    single_cluster = [
        SampleScore(score=Score(value=float(i % 2)), sample_metadata={"c": "only"})
        for i in range(10)
    ]
    with pytest.raises(ValueError, match="at least two clusters"):
        ci_wilson(cluster="c")(single_cluster)
    with pytest.raises(ValueError, match="at least two clusters"):
        ci_wilson(cluster="c")(
            [SampleScore(score=Score(value=1.0), sample_metadata={"c": "only"})]
        )
    with pytest.raises(ValueError, match="at least two clusters"):
        ci_wilson(cluster="c")([])


def test_ci_wilson_cluster_validation():
    # missing/None/NaN cluster ids raise (shared _cluster_partition semantics),
    # and validation is not masked by the empty/singleton short-circuit
    with pytest.raises(ValueError, match="has no cluster metadata"):
        ci_wilson(cluster="c")([SampleScore(score=Score(value=1.0))])
    with pytest.raises(ValueError, match="has no cluster metadata"):
        ci_wilson(cluster="c")(
            [
                SampleScore(
                    score=Score(value=1.0), sample_metadata={"c": float("nan")}
                ),
                SampleScore(score=Score(value=0.0), sample_metadata={"c": "a"}),
            ]
        )


def test_ci_wilson_converts_values_exactly_once():
    # ValueToFloat is an arbitrary callable and need not be pure: the metric
    # must convert each score exactly once and reuse the cached values for
    # p_hat and the cluster partition
    calls = {"count": 0}

    def counting_to_float(value):
        calls["count"] += 1
        return float(value)

    scores = [
        SampleScore(score=Score(value=float(i % 2)), sample_metadata={"c": i % 3})
        for i in range(12)
    ]
    ci_wilson(to_float=counting_to_float, cluster="c")(scores)
    assert calls["count"] == len(scores)
    calls["count"] = 0
    ci_wilson(to_float=counting_to_float)(scores)
    assert calls["count"] == len(scores)


def test_ci_wilson_metric_end_to_end():
    # verify the dict value flattens into per-key EvalMetric entries with
    # group "ci_wilson" (distinct from ci()'s group) in a real eval log
    from inspect_ai.scorer import scorer

    @scorer(metrics=[ci_wilson()])
    def binary_value_scorer():
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=float(state.input_text))

        return score

    task = Task(
        dataset=[Sample(input=str(v), target="-") for v in (0, 1, 1, 1)],
        scorer=binary_value_scorer(),
    )
    log = eval(task, model="mockllm/model", display="none")[0]

    assert log.results is not None
    metrics = log.results.scores[0].metrics
    assert set(metrics) >= {"lower", "upper"}
    assert metrics["lower"].group == "ci_wilson"
    assert metrics["upper"].group == "ci_wilson"
    lower, upper = wilson_reference(0.75, 4, Z_975)
    assert metrics["lower"].value == pytest.approx(lower, rel=1e-9)
    assert metrics["upper"].value == pytest.approx(upper, rel=1e-9)


def test_grouped_empty_scores_returns_degenerate_shape() -> None:
    # #5150: the metric owns its empty case, reporting the aggregate key
    # instead of degrading to a bare NaN synthesized upstream.
    result = cast(dict[str, float], grouped(mean(), group_key="group")([]))
    assert list(result.keys()) == ["all"]
    assert math.isnan(result["all"])


def test_grouped_empty_scores_with_all_false_returns_empty_dict() -> None:
    result = cast(dict[str, float], grouped(mean(), group_key="group", all=False)([]))
    assert result == {}


def _pass_fail_task(to_float: Callable[[Value], float], epochs: Epochs) -> Task:
    verdicts: dict[int | str, str] = {1: "pass", 2: "pass", 3: "pass", 4: "fail"}

    @scorer(metrics=[accuracy(to_float=to_float)])
    def pass_fail():
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=verdicts[state.sample_id])

        return score

    return Task(
        dataset=[Sample(input="q", id=sample_id) for sample_id in (1, 2, 3, 4)],
        scorer=pass_fail(),
        epochs=epochs,
    )


def _dict_score_task(on_missing: Literal["error", "skip"], epochs: int) -> Task:
    values: dict[int | str, dict[str, float | None]] = {
        1: {"x": 1.0},
        2: {"x": 1.0},
        3: {"x": None},
        4: {"x": 0.5},
    }

    @scorer(metrics=[aggregate("x", agg=mean(), on_missing=on_missing)])
    def dict_score():
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=values[state.sample_id])

        return score

    return Task(
        dataset=[Sample(input="q", id=sample_id) for sample_id in (1, 2, 3, 4)],
        scorer=dict_score(),
        epochs=epochs,
    )


@pytest.mark.parametrize("epochs", [1, 2])
def test_pass_fail_converter_on_reducer_scores_at_any_epoch_count(epochs: int) -> None:
    """Epochs(n, mean_score(value_to_float=...)) scores pass/fail the same at 1 and 2 epochs."""
    to_float = value_to_float(correct="pass", incorrect="fail")
    log = eval(
        _pass_fail_task(to_float, Epochs(epochs, mean_score(value_to_float=to_float))),
        model="mockllm/model",
        display="none",
    )[0]

    assert log.status == "success", log.error
    assert log.results is not None
    assert log.results.scores[0].metrics["accuracy"].value == pytest.approx(0.75)
    assert log.reductions is not None
    reduced_values = [sample.value for sample in log.reductions[0].samples]
    assert reduced_values.count(1.0) == 3
    assert reduced_values.count(0.0) == 1


@pytest.mark.parametrize("epochs", [1, 2])
def test_aggregate_skip_ignores_none_at_any_epoch_count(epochs: int) -> None:
    """None stays missing, so skip averages the three present values at 1 and 2 epochs."""
    log = eval(_dict_score_task("skip", epochs), model="mockllm/model", display="none")[
        0
    ]

    assert log.status == "success", log.error
    assert log.results is not None
    assert log.results.scores[0].metrics["aggregate"].value == pytest.approx(2.5 / 3)


@pytest.mark.parametrize("epochs", [1, 2])
def test_aggregate_error_raises_on_none_at_any_epoch_count(epochs: int) -> None:
    """The default on_missing='error' raises for an all-None key at 1 and 2 epochs."""
    with pytest.raises(ValueError, match="is None"):
        eval(
            _dict_score_task("error", epochs),
            model="mockllm/model",
            display="none",
            debug_errors=True,
        )


def test_two_epoch_mean_skips_missing_epoch() -> None:
    """A None epoch is left out of the mean, not converted to 0.0."""

    @scorer(metrics=[aggregate("x", agg=mean())])
    def dict_score():
        async def score(state: TaskState, target: Target) -> Score:
            value = 1.0 if state.epoch == 1 else None
            return Score(value={"x": value})

        return score

    log = eval(
        Task(dataset=[Sample(input="q", id=1)], scorer=dict_score(), epochs=2),
        model="mockllm/model",
        display="none",
    )[0]

    assert log.status == "success", log.error
    assert log.results is not None
    assert log.results.scores[0].metrics["aggregate"].value == pytest.approx(1.0)
    assert log.reductions is not None
    assert log.reductions[0].samples[0].value == {"x": 1.0}


def _key_results(
    values_per_sample: list[list[dict[str, Any]]],
    metrics: list[Metric | dict[str, list[Metric]]],
    reducers: ScoreReducer | list[ScoreReducer] | None,
) -> dict[str, EvalScore]:
    """EvalScores from eval_results(), by score name."""

    @scorer(metrics=metrics)
    def dict_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            raise NotImplementedError

        return score

    scores = [
        {
            "dict_scorer": SampleScore(
                score=Score(value=value),
                sample_id=sample_id,
                scorer="dict_scorer",
            )
        }
        for sample_id, epochs in enumerate(values_per_sample, start=1)
        for value in epochs
    ]
    results, _ = eval_results(
        samples=len(values_per_sample),
        scores=scores,
        reducers=reducers,
        scorers=[dict_scorer()],
        metrics=None,
        scorer_names=["dict_scorer"],
    )
    return {eval_score.name: eval_score for eval_score in results.scores}


def _metric_values(eval_score: EvalScore) -> dict[str, Any]:
    return {name: metric.value for name, metric in eval_score.metrics.items()}


_ONE_KEY_VALUES: list[list[dict[str, Any]]] = [
    [{"k": 1}],
    [{"k": 0}],
    [{"k": None}],
    [{"k": float("nan")}],
]


def test_per_key_metrics_treat_none_as_unscored() -> None:
    """A None under a key is left out of per-key metrics and counted as unscored, like NaN."""
    results = _key_results(
        _ONE_KEY_VALUES, [{"k": [mean(), accuracy(), stderr()]}], reducers=[]
    )
    k = results["k"]
    assert _metric_values(k) == {
        "mean": pytest.approx(0.5),
        "accuracy": pytest.approx(0.5),
        "stderr": pytest.approx(0.5),
    }
    assert k.scored_samples == 2
    assert k.unscored_samples == 2


@pytest.mark.parametrize(
    "on_missing,expected",
    [("skip", 0.5), ("zero", 1 / 3)],
)
def test_aggregate_still_applies_on_missing_to_none(
    on_missing: Literal["skip", "zero"], expected: float
) -> None:
    """aggregate() still sees None as missing, alongside per-key metrics on the same key."""
    results = _key_results(
        _ONE_KEY_VALUES,
        [{"k": [mean()]}, aggregate("k", mean(), on_missing=on_missing)],
        reducers=[],
    )
    whole = results["dict_scorer"]
    assert whole.metrics["aggregate"].value == pytest.approx(expected)
    # aggregate is a whole-score metric: its counts come from root values
    assert whole.scored_samples == 4
    assert whole.unscored_samples == 0
    assert results["k"].metrics["mean"].value == pytest.approx(0.5)


def test_aggregate_error_on_none_unchanged() -> None:
    with pytest.raises(ValueError, match="is None"):
        _key_results(_ONE_KEY_VALUES, [aggregate("k", mean())], reducers=[])


@pytest.mark.parametrize(
    "reducers,expected",
    [(None, (0.5, 2, 0)), ([], (1 / 3, 3, 1))],
    ids=["mean_reducer", "no_reducer"],
)
def test_per_key_none_handling_matches_with_and_without_reducer(
    reducers: list[ScoreReducer] | None, expected: tuple[float, int, int]
) -> None:
    """None is dropped from the mean whether or not epochs are reduced first."""
    results = _key_results(
        [[{"k": True}, {"k": None}], [{"k": False}, {"k": False}]],
        [{"k": [mean()]}],
        reducers=reducers,
    )
    k = results["k"]
    assert k.metrics["mean"].value == pytest.approx(expected[0])
    assert k.scored_samples == expected[1]
    assert k.unscored_samples == expected[2]


@pytest.mark.parametrize(
    "reducer",
    [at_least(1), mode_score(), majority_score(), max_score()],
    ids=["at_least", "mode", "majority", "max"],
)
def test_all_none_key_reaches_aggregate_as_missing(reducer: ScoreReducer) -> None:
    """Every reducer keeps an all-None key as None, so aggregate(on_missing=...) applies."""
    values: list[list[dict[str, Any]]] = [
        [{"k": None}, {"k": None}],
        [{"k": 1}, {"k": 1}],
    ]
    zero = _key_results(
        values, [aggregate("k", mean(), on_missing="zero")], reducers=reducer
    )
    assert zero["dict_scorer"].metrics["aggregate"].value == pytest.approx(0.5)
    with pytest.raises(ValueError, match="is None"):
        _key_results(values, [aggregate("k", mean())], reducers=reducer)
