from collections import namedtuple
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import reduce
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from inspect_ai import Epochs, Task, eval
from inspect_ai._eval.score import score
from inspect_ai._eval.task.results import (
    ScorerInfo,
    compute_eval_scores_for_views,
    reduce_scores,
)
from inspect_ai._util.registry import registry_info
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    EffectiveEpochReducer,
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalMetric,
    EvalResults,
    EvalScore,
    EvalSpec,
    ProvenanceData,
    edit_score,
    effective_epoch_reducer,
    headline_metric,
    read_eval_log,
    recompute_metrics,
    write_eval_log,
)
from inspect_ai.scorer import (
    Metric,
    SampleScore,
    Score,
    ScoreEdit,
    Scorer,
    ScoreReducer,
    ScoreReducers,
    Target,
    Value,
    ValueToFloat,
    accuracy,
    at_least,
    collect_score,
    grouped,
    includes,
    majority_score,
    match,
    max_score,
    mean,
    mean_score,
    median_score,
    metric,
    min_score,
    mode_score,
    precomputed_scores,
    score_reducer,
    scorer,
    value_to_float,
)
from inspect_ai.scorer._reducer import create_reducers
from inspect_ai.scorer._reducer.reducer import pass_at, pass_k
from inspect_ai.scorer._reducer.registry import reducer_log_name
from inspect_ai.solver import TaskState

avg_reducer = mean_score()
median_reducer = median_score()
mode_reducer = mode_score()
majority_reducer = majority_score()
max_reducer = max_score()
min_reducer = min_score()
at_least_3_reducer = at_least(3)
at_least_4_reducer = at_least(4)
at_least_5_reducer = at_least(5, 3)
pass_at_2_no_threshhold = pass_at(2)
pass_at_3_threshhold = pass_at(3, 2)
pass_at_5_no_threshhold = pass_at(5)
pass_at_5_threshhold = pass_at(5, 2)
pass_k_2_no_threshold = pass_k(2)
pass_k_3_threshold = pass_k(3, 2)
pass_k_5_no_threshold = pass_k(5)
pass_k_5_threshold = pass_k(5, 2)
collect_reducer = collect_score()


def test_simple_reducers() -> None:
    _test_simple_reducers_impl(include_nan=False)


def test_nan_simple_reducers() -> None:
    _test_simple_reducers_impl(include_nan=True)


def test_all_nan_simple_reducers() -> None:
    simple_scores = [
        Score(value=float("nan")),
        Score(value=float("nan")),
        Score(value=float("nan")),
    ]

    assert _is_nan(avg_reducer(simple_scores).value)
    assert _is_nan(median_reducer(simple_scores).value)
    assert _is_nan(mode_reducer(simple_scores).value)
    assert _is_nan(max_reducer(simple_scores).value)
    assert _is_nan(min_reducer(simple_scores).value)
    assert _is_nan(at_least_3_reducer(simple_scores).value)
    assert _is_nan(pass_at_2_no_threshhold(simple_scores).value)
    assert _is_nan(pass_at_3_threshhold(simple_scores).value)
    assert _is_nan(pass_at_5_no_threshhold(simple_scores).value)
    assert _is_nan(pass_at_5_threshhold(simple_scores).value)
    assert _is_nan(pass_k_2_no_threshold(simple_scores).value)
    assert _is_nan(pass_k_3_threshold(simple_scores).value)
    assert _is_nan(pass_k_5_no_threshold(simple_scores).value)
    assert _is_nan(pass_k_5_threshold(simple_scores).value)


def test_empty_simple_reducers() -> None:
    # An empty score list reaches the reducer when a sample produced no scores;
    # every reducer should fall back to NaN instead of raising IndexError.
    empty_scores: list[Score] = []

    assert _is_nan(avg_reducer(empty_scores).value)
    assert _is_nan(median_reducer(empty_scores).value)
    assert _is_nan(mode_reducer(empty_scores).value)
    assert _is_nan(max_reducer(empty_scores).value)
    assert _is_nan(min_reducer(empty_scores).value)
    assert _is_nan(at_least_3_reducer(empty_scores).value)
    assert _is_nan(pass_at_2_no_threshhold(empty_scores).value)
    assert _is_nan(pass_at_3_threshhold(empty_scores).value)
    assert _is_nan(pass_at_5_no_threshhold(empty_scores).value)
    assert _is_nan(pass_at_5_threshhold(empty_scores).value)
    assert _is_nan(pass_k_2_no_threshold(empty_scores).value)
    assert _is_nan(pass_k_3_threshold(empty_scores).value)
    assert _is_nan(pass_k_5_no_threshold(empty_scores).value)
    assert _is_nan(pass_k_5_threshold(empty_scores).value)


def test_list_reducers() -> None:
    _test_list_reducers_impl(include_nan=False)


def test_nan_list_reducers() -> None:
    _test_list_reducers_impl(include_nan=True)


def test_all_nan_list_reducers() -> None:
    list_scores = [
        Score(value=[float("nan"), float("nan")]),
        Score(value=[float("nan"), float("nan")]),
        Score(value=[float("nan"), float("nan")]),
    ]

    def assert_list_nan(x: Any) -> bool:
        return isinstance(x, list) and all(_is_nan(v) for v in x)

    reduced = avg_reducer(list_scores).value
    assert_list_nan(reduced)
    reduced = median_reducer(list_scores).value
    assert_list_nan(reduced)
    reduced = mode_reducer(list_scores).value
    assert_list_nan(reduced)
    reduced = max_reducer(list_scores).value
    assert_list_nan(reduced)
    reduced = min_reducer(list_scores).value
    assert_list_nan(reduced)
    reduced = at_least_3_reducer(list_scores).value
    assert_list_nan(reduced)
    reduced = pass_at_2_no_threshhold(list_scores).value
    assert_list_nan(reduced)
    reduced = pass_k_2_no_threshold(list_scores).value
    assert_list_nan(reduced)


def test_list_reducers_mismatched_lengths_raise() -> None:
    # Lists that differ in length across epochs can't be reduced index-by-index.
    # Depending on which epoch came first this previously either crashed with a
    # cryptic IndexError or silently dropped the trailing values; now it should
    # raise a clear ValueError pointing at the inconsistency.
    list_score_sets = [
        [
            Score(value=[1, 2, 3]),
            Score(value=[1, 2]),
        ],
        [
            Score(value=[1, 2]),
            Score(value=[1, 2, 3]),
        ],
    ]

    for list_scores in list_score_sets:
        for reducer in [
            avg_reducer,
            median_reducer,
            mode_reducer,
            max_reducer,
            min_reducer,
            at_least_3_reducer,
            pass_at_2_no_threshhold,
            pass_k_2_no_threshold,
        ]:
            with pytest.raises(ValueError, match="mismatched length"):
                reducer(list_scores)


def test_dict_reducers_mismatched_keys_raise() -> None:
    # Dicts with different keys across epochs can't be reduced key-by-key. The
    # missing key previously surfaced as a cryptic KeyError (or was silently
    # ignored); now it should raise a clear ValueError.
    dict_score_sets = [
        [
            Score(value={"coolness": 5, "spiciness": 1}),
            Score(value={"coolness": 4}),
        ],
        [
            Score(value={"coolness": 4}),
            Score(value={"coolness": 5, "spiciness": 1}),
        ],
    ]

    for dict_scores in dict_score_sets:
        for reducer in [
            avg_reducer,
            median_reducer,
            mode_reducer,
            max_reducer,
            min_reducer,
            at_least_3_reducer,
            pass_at_2_no_threshhold,
            pass_k_2_no_threshold,
        ]:
            with pytest.raises(ValueError, match="mismatched key"):
                reducer(dict_scores)


def test_nan_root_list_reducers() -> None:
    # Mix of list-shaped scores and NaN-at-root unscored sentinels. The
    # NaN-at-root entries should be skipped, with reduction computed over
    # the list-shaped subset (1, 1).
    list_scores = [
        Score(value=[1, 2]),
        Score(value=[4, 3]),
        Score(value=float("nan")),
        Score(value=[3, 1]),
        Score(value=[1, 2]),
        Score(value=float("nan")),
        Score(value=[1, 2]),
    ]

    assert avg_reducer(list_scores).value == [2, 2]
    assert median_reducer(list_scores).value == [1, 2]
    assert mode_reducer(list_scores).value == [1, 2]
    assert max_reducer(list_scores).value == [4, 3]
    assert min_reducer(list_scores).value == [1, 1]
    assert at_least_3_reducer(list_scores).value == [1, 1]
    assert pass_at_2_no_threshhold(list_scores).value == [1, 1]
    assert pass_k_2_no_threshold(list_scores).value == [1, 1]


def test_all_nan_root_list_reducers() -> None:
    # When every score is NaN-at-root, list reducers fall through to a
    # NaN-scalar Score (no list shape to construct from).
    list_scores = [
        Score(value=float("nan")),
        Score(value=float("nan")),
        Score(value=float("nan")),
    ]

    assert _is_nan(avg_reducer(list_scores).value)
    assert _is_nan(median_reducer(list_scores).value)
    assert _is_nan(mode_reducer(list_scores).value)
    assert _is_nan(max_reducer(list_scores).value)
    assert _is_nan(min_reducer(list_scores).value)
    assert _is_nan(at_least_3_reducer(list_scores).value)
    assert _is_nan(pass_at_2_no_threshhold(list_scores).value)
    assert _is_nan(pass_k_2_no_threshold(list_scores).value)


def test_dict_reducers() -> None:
    _test_dict_reducers_impl(include_nan=False)


def test_nan_dict_reducers() -> None:
    _test_dict_reducers_impl(include_nan=True)


def test_all_nan_dict_reducers() -> None:
    dict_scores = [
        Score(value={"coolness": float("nan"), "spiciness": float("nan")}),
        Score(value={"coolness": float("nan"), "spiciness": float("nan")}),
        Score(value={"coolness": float("nan"), "spiciness": float("nan")}),
    ]

    def assert_dict_nan(x: Any) -> bool:
        return (
            isinstance(x, dict)
            and all(key in x for key in ["coolness", "spiciness"])
            and all(_is_nan(v) for v in x.values())
        )

    reduced = avg_reducer(dict_scores).value
    assert_dict_nan(reduced)
    reduced = median_reducer(dict_scores).value
    assert_dict_nan(reduced)
    reduced = mode_reducer(dict_scores).value
    assert_dict_nan(reduced)
    reduced = max_reducer(dict_scores).value
    assert_dict_nan(reduced)
    reduced = min_reducer(dict_scores).value
    assert_dict_nan(reduced)
    reduced = at_least_3_reducer(dict_scores).value
    assert_dict_nan(reduced)
    reduced = pass_at_2_no_threshhold(dict_scores).value
    assert_dict_nan(reduced)
    reduced = pass_k_2_no_threshold(dict_scores).value
    assert_dict_nan(reduced)


def test_nan_root_dict_reducers() -> None:
    # Mix of dict-shaped scores and NaN-at-root unscored sentinels. The
    # NaN-at-root entries should be skipped, with reduction computed over
    # the dict-shaped subset.
    dict_scores = [
        Score(value={"coolness": 5, "spiciness": 1}),
        Score(value={"coolness": 4, "spiciness": 1}),
        Score(value=float("nan")),
        Score(value={"coolness": 3, "spiciness": 1}),
        Score(value={"coolness": 2, "spiciness": 1}),
        Score(value={"coolness": 1, "spiciness": 21}),
        Score(value=float("nan")),
    ]

    assert avg_reducer(dict_scores).value == {"coolness": 3, "spiciness": 5}
    assert median_reducer(dict_scores).value == {"coolness": 3, "spiciness": 1}
    assert mode_reducer(dict_scores).value == {"coolness": 5, "spiciness": 1}
    assert max_reducer(dict_scores).value == {"coolness": 5, "spiciness": 21}
    assert min_reducer(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert at_least_3_reducer(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert at_least_4_reducer(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert at_least_5_reducer(dict_scores).value == {"coolness": 0, "spiciness": 0}
    assert pass_at_2_no_threshhold(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert pass_k_2_no_threshold(dict_scores).value == {"coolness": 1, "spiciness": 1}


def test_all_nan_root_dict_reducers() -> None:
    # When every score is NaN-at-root, dict reducers fall through to a
    # NaN-scalar Score (no dict shape to construct from).
    scores = [
        Score(value=float("nan")),
        Score(value=float("nan")),
        Score(value=float("nan")),
    ]

    assert _is_nan(avg_reducer(scores).value)
    assert _is_nan(median_reducer(scores).value)
    assert _is_nan(mode_reducer(scores).value)
    assert _is_nan(max_reducer(scores).value)
    assert _is_nan(min_reducer(scores).value)
    assert _is_nan(at_least_3_reducer(scores).value)
    assert _is_nan(pass_at_2_no_threshhold(scores).value)
    assert _is_nan(pass_k_2_no_threshold(scores).value)


def test_nan_root_first_score_dict_reducers() -> None:
    # Regression test: when the FIRST score is NaN-at-root, the reducer
    # must still detect the dict shape from a later score and produce a
    # dict-valued reduction (rather than dispatching to the scalar branch).
    dict_scores = [
        Score(value=float("nan")),
        Score(value={"coolness": 4, "spiciness": 1}),
        Score(value={"coolness": 2, "spiciness": 1}),
    ]

    assert avg_reducer(dict_scores).value == {"coolness": 3, "spiciness": 1}
    assert max_reducer(dict_scores).value == {"coolness": 4, "spiciness": 1}
    assert min_reducer(dict_scores).value == {"coolness": 2, "spiciness": 1}


def test_dict_reducer_value_to_float_applied_once() -> None:
    # A custom value_to_float should be applied once per value, like the scalar
    # and list branches. Halving isn't idempotent, so applying it twice in the
    # dict branch halves each value again (mean 1.5 instead of 3.0).
    def half(value: Value) -> float:
        assert isinstance(value, (int, float))
        return value / 2

    dict_scores = [Score(value={"x": 4}), Score(value={"x": 8})]
    assert mean_score(value_to_float=half)(dict_scores).value == {"x": 3.0}
    assert median_score(value_to_float=half)(dict_scores).value == {"x": 3.0}


def test_dict_stat_skips_none_before_conversion() -> None:
    # None is missing. Converting it first makes it 0.0, so the mean of
    # 1.0 and None would be 0.5 instead of 1.0.
    scores = [
        Score(value={"x": 1.0, "y": None}),
        Score(value={"x": None, "y": None}),
    ]
    assert avg_reducer(scores).value == {"x": 1.0, "y": None}
    assert median_reducer(scores).value == {"x": 1.0, "y": None}
    assert avg_reducer([Score(value={"x": None})]).value == {"x": None}


def test_dict_stat_nan_key_stays_nan_when_mixed_with_none() -> None:
    scores = [
        Score(value={"x": float("nan")}),
        Score(value={"x": None}),
    ]
    reduced = avg_reducer(scores).value
    assert isinstance(reduced, dict)
    assert _is_nan(reduced["x"])


_NAN = float("nan")

# Reduced value of one dict key across epochs for every built-in reducer that
# accepts dict scores. Every reducer skips None, keeps an all-None key as None
# (so aggregate(on_missing=...) still sees it as missing), and gives NaN when
# only NaN is left. majority counts None and NaN toward the panel size.
_NONE_REDUCTION_REDUCERS: dict[str, ScoreReducer] = {
    "mean": mean_score(),
    "median": median_score(),
    "pass_at_1": pass_at(1),
    "pass_k_1": pass_k(1),
    "mode": mode_score(),
    "majority": majority_score(),
    "max": max_score(),
    "min": min_score(),
    "at_least_1": at_least(1),
}
_NONE_REDUCTION_CASES: list[tuple[list[float | int | None], list[Any]]] = [
    # epochs           mean  median pass@1 pass^1 mode  majority max   min   at_least_1
    ([1, None], [1, 1, 1, 1, 1, _NAN, 1, 1, 1]),
    ([0, None], [0, 0, 0, 0, 0, _NAN, 0, 0, 0]),
    ([None, None], [None] * 9),
    ([1, None, None], [1, 1, 1, 1, 1, _NAN, 1, 1, 1]),
    ([-1, None], [-1, -1, 0, 0, -1, _NAN, -1, -1, 0]),
    ([_NAN, None], [_NAN] * 9),
]


@pytest.mark.parametrize(
    "epochs,expected",
    _NONE_REDUCTION_CASES,
    ids=[str(epochs) for epochs, _ in _NONE_REDUCTION_CASES],
)
def test_dict_reducers_treat_none_consistently(
    epochs: list[float | int | None], expected: list[Any]
) -> None:
    scores = [Score(value={"k": value}) for value in epochs]
    for (name, reducer), want in zip(_NONE_REDUCTION_REDUCERS.items(), expected):
        reduced = reducer(scores).value
        assert isinstance(reduced, dict)
        got = reduced["k"]
        if want is None:
            assert got is None, name
        elif _is_nan(want):
            assert _is_nan(got), f"{name}: {got!r}"
        else:
            assert got == want, f"{name}: {got!r}"


@pytest.mark.parametrize("name", list(_NONE_REDUCTION_REDUCERS))
def test_root_unscored_epoch_with_none_key_is_unscored(name: str) -> None:
    # Score.unscored() is NaN for every key, so it combines with a None key
    # the same way a NaN under the key does.
    reducer = _NONE_REDUCTION_REDUCERS[name]
    reduced = reducer([Score.unscored(), Score(value={"k": None})]).value
    assert isinstance(reduced, dict) and _is_nan(reduced["k"])


def test_at_least_counts_only_usable_values() -> None:
    # None and NaN can't count toward k, so too few usable values is a miss.
    # A threshold of 0 would count None as a hit if it were converted to 0.0.
    reduce = at_least(2, value=0)
    for missing in [None, _NAN]:
        scores = [Score(value={"k": 1}), Score(value={"k": missing})]
        assert reduce(scores).value == {"k": 0}


def test_dict_stat_leaves_out_nan_like_scalars_with_custom_converter() -> None:
    # A converter that does not preserve NaN sees it in every shape, as before.
    reduce = mean_score(value_to_float=lambda v: float(v == "pass"))
    nan_epoch = Score(value={"k": _NAN})
    assert reduce([Score(value={"k": "pass"}), nan_epoch]).value == {"k": 0.5}
    assert reduce([Score(value="pass"), Score(value=_NAN)]).value == 0.5


def test_majority_counts_none_toward_panel() -> None:
    # None withholds a vote without lowering the bar: 2 of 3 is a majority,
    # 1 of 3 is not, and None never wins.
    reduce = majority_score()
    assert reduce([Score(value={"k": v}) for v in [1, 1, None]]).value == {"k": 1}
    for votes in ([1, None, None], [1, None, _NAN]):
        reduced = reduce([Score(value={"k": v}) for v in votes]).value
        assert isinstance(reduced, dict) and _is_nan(reduced["k"])


def test_score_unscored() -> None:
    # Score.unscored() constructs a NaN-valued Score and preserves
    # answer/explanation/metadata.
    s = Score.unscored(
        answer="?", explanation="scanner returned None", metadata={"reason": "error"}
    )
    assert _is_nan(s.value)
    assert s.answer == "?"
    assert s.explanation == "scanner returned None"
    assert s.metadata == {"reason": "error"}


def test_reducer_preserve_metadata() -> None:
    simple_scores = [
        # first five scores are identical
        Score(
            value=1,
            answer="1",
            explanation="An explanation",
            reason="no_response",
            metadata={"foo": "bar"},
        ),
        Score(
            value=1,
            answer="1",
            explanation="An explanation",
            reason="no_response",
            metadata={"foo": "bar"},
        ),
        Score(
            value=1,
            answer="1",
            explanation="An explanation",
            reason="no_response",
            metadata={"foo": "bar"},
        ),
        Score(
            value=1,
            answer="1",
            explanation="An explanation",
            reason="no_response",
            metadata={"foo": "bar"},
        ),
        Score(
            value=1,
            answer="1",
            explanation="An explanation",
            reason="no_response",
            metadata={"foo": "bar"},
        ),
        # last score is different
        Score(
            value=2,
            answer="2",
            explanation="Different explanation",
            reason="refusal",
            metadata={"foo": "BAZ"},
        ),
    ]

    reducers = [
        avg_reducer,
        median_reducer,
        mode_reducer,
        max_reducer,
        min_reducer,
        at_least_3_reducer,
        pass_at_2_no_threshhold,
        pass_k_2_no_threshold,
    ]

    # verify that other fields are set only if equal across all samples
    for reducer in reducers:
        # reduce all scores _including_ the last one that's different
        reduced = reducer(simple_scores)
        assert reduced.answer is None
        assert reduced.explanation is None
        assert reduced.reason is None
        assert reduced.metadata == simple_scores[0].metadata
        # reduce all scores _except_ the last one
        reduced = reducer(simple_scores[:-1])
        assert reduced.answer == simple_scores[0].answer
        assert reduced.explanation == simple_scores[0].explanation
        assert reduced.reason == simple_scores[0].reason
        assert reduced.metadata == simple_scores[0].metadata

    # verify that other fields are preserved for a single epoch
    for reducer in reducers:
        reduced = reducer([simple_scores[0]])
        assert reduced.answer == simple_scores[0].answer
        assert reduced.explanation == simple_scores[0].explanation
        assert reduced.reason == simple_scores[0].reason
        assert reduced.metadata == simple_scores[0].metadata


def test_reducer_preserve_reason_all_nan() -> None:
    """Reason retention across epochs when all scores are unscored (NaN).

    The `_nan_score` path (all epochs unscored) should follow the same
    "retain only if equal across all Scores" rule for `reason` as the
    ordinary reduce path.
    """
    same_reason_scores = [
        Score.unscored(reason="no_response"),
        Score.unscored(reason="no_response"),
        Score.unscored(reason="no_response"),
    ]
    different_reason_scores = [
        Score.unscored(reason="no_response"),
        Score.unscored(reason="refusal"),
        Score.unscored(reason="no_response"),
    ]

    reducers = [
        avg_reducer,
        median_reducer,
        mode_reducer,
        max_reducer,
        min_reducer,
        at_least_3_reducer,
        pass_at_2_no_threshhold,
        pass_k_2_no_threshold,
    ]

    for reducer in reducers:
        reduced = reducer(same_reason_scores)
        assert _is_nan(reduced.value)
        assert reduced.reason == "no_response"

        reduced = reducer(different_reason_scores)
        assert _is_nan(reduced.value)
        assert reduced.reason is None


@dataclass
class Foo:
    foo: bool


class DifficultyLevel(Enum):
    EASY = 1
    MEDIUM = 2
    HARD = 3


Point = namedtuple("Point", ["x", "y"])  # noqa: F821


def test_complex_metadata_reduce():
    list_scores = [
        Score(
            value=1,
            answer="A",
            explanation="It is A",
            metadata={
                "foo": Foo(foo=True),
                "count": 5,
                "probability": 0.75,
                "tags": ["math", "algebra"],
                "user": {"id": 123, "name": "John"},
                "timestamp": datetime.now(timezone.utc),
                "difficulty": DifficultyLevel.MEDIUM,
                "optional_data": None,
                "stats": {"attempts": 3, "success_rate": 0.67},
                "frozen_set": frozenset([1, 2, 3]),
                "point": Point(x=1, y=2),
            },
        ),
        Score(
            value=1,
            answer="A",
            explanation="It is A",
            metadata={
                "foo": Foo(foo=True),
                "count": 5,
                "probability": 0.75,
                "tags": ["math", "algebra"],
                "user": {"id": 123, "name": "John"},
                "timestamp": datetime.now(timezone.utc),
                "difficulty": DifficultyLevel.MEDIUM,
                "optional_data": None,
                "stats": {"attempts": 3, "success_rate": 0.67},
                "frozen_set": frozenset([1, 2, 3]),
                "point": Point(x=1, y=2),
            },
        ),
        Score(
            value=1,
            answer="A",
            explanation="It is A",
            metadata={
                "foo": Foo(foo=True),
                "count": 5,
                "probability": 0.75,
                "tags": ["math", "algebra"],
                "user": {"id": 123, "name": "John"},
                "timestamp": datetime.now(timezone.utc),
                "difficulty": DifficultyLevel.MEDIUM,
                "optional_data": None,
                "stats": {"attempts": 3, "success_rate": 0.67},
                "frozen_set": frozenset([1, 2, 3]),
                "point": Point(x=1, y=2),
            },
        ),
    ]

    reduced = avg_reducer(list_scores)
    assert reduced.value == 1
    assert reduced.answer == "A"
    assert reduced.explanation == "It is A"
    assert reduced.metadata == list_scores[0].metadata


@score_reducer(name="add_em_up")
def sum(value_to_float: ValueToFloat = value_to_float()) -> ScoreReducer:
    def sum(scores: list[Score]) -> Score:
        value = reduce(lambda x, y: x + value_to_float(y.value), scores, 0.0)
        return Score(value=value)

    return sum


def test_scorer_lookup():
    assert create_reducers("add_em_up")


@score_reducer(name="top_5")
def top_five() -> ScoreReducer:
    def reduce(scores: list[Score]) -> Score:
        return scores[0]

    return reduce


def test_create_reducers_exact_name_with_trailing_digits() -> None:
    # Regression: a custom reducer whose registered name happens to end in
    # `_<digits>` (e.g. "top_5") must be looked up literally rather than
    # being rewritten by the at_least_k / pass_at_k convenience regex into
    # a lookup of "top" with k=5.
    reducers = create_reducers("top_5")
    assert reducers is not None and len(reducers) == 1
    info = registry_info(reducers[0])
    assert info.name == "top_5"

    # built-in `_<k>` shorthand must still work
    assert create_reducers("at_least_2")
    assert create_reducers("pass_at_3")
    assert create_reducers("pass_k_3")


def test_parameterized_reducer_log_name_includes_k() -> None:
    # Registry metadata keeps the stable factory lookup name while log names
    # are derived from the registered parameters.
    r3 = at_least(3)
    assert registry_info(r3).name.endswith("at_least")
    # creating another instance must not retroactively affect r3
    _ = at_least(7)
    assert registry_info(r3).name.endswith("at_least")
    # log names remain parameterized without replacing the registry key
    assert reducer_log_name(r3) == "at_least_3"
    assert reducer_log_name(pass_at(4)) == "pass_at_4"
    assert reducer_log_name(pass_k(4)) == "pass_k_4"


def test_max_reducer_dict_per_key_nan_order_independent() -> None:
    # Regression: max_score's bespoke dict path fed raw per-key values to
    # builtin max() without filtering NaN. Because NaN compares False with
    # everything, the result depended on epoch order. The scalar path and
    # _compute_dict_stat already filter via _is_reducible; the dict/list
    # max paths must do the same.
    nan_first = [Score(value={"x": float("nan")}), Score(value={"x": 1.0})]
    one_first = [Score(value={"x": 1.0}), Score(value={"x": float("nan")})]
    assert max_reducer(nan_first).value == {"x": 1.0}
    assert max_reducer(one_first).value == {"x": 1.0}

    # list path
    nan_first_l = [Score(value=[float("nan")]), Score(value=[1.0])]
    one_first_l = [Score(value=[1.0]), Score(value=[float("nan")])]
    assert max_reducer(nan_first_l).value == [1.0]
    assert max_reducer(one_first_l).value == [1.0]

    # all-NaN per key falls back to NaN for that key
    all_nan = [Score(value={"x": float("nan")}), Score(value={"x": float("nan")})]
    reduced = max_reducer(all_nan).value
    assert isinstance(reduced, dict) and _is_nan(reduced["x"])


def test_min_reducer_dict_per_key_nan_order_independent() -> None:
    # Mirrors test_max_reducer_dict_per_key_nan_order_independent: min_score's
    # dict/list paths must filter NaN via _is_reducible just as max_score's
    # do, so the per-key minimum does not depend on epoch order.
    nan_first = [Score(value={"x": float("nan")}), Score(value={"x": 1.0})]
    one_first = [Score(value={"x": 1.0}), Score(value={"x": float("nan")})]
    assert min_reducer(nan_first).value == {"x": 1.0}
    assert min_reducer(one_first).value == {"x": 1.0}

    # list path
    nan_first_l = [Score(value=[float("nan")]), Score(value=[1.0])]
    one_first_l = [Score(value=[1.0]), Score(value=[float("nan")])]
    assert min_reducer(nan_first_l).value == [1.0]
    assert min_reducer(one_first_l).value == [1.0]

    # all-NaN per key falls back to NaN for that key
    all_nan = [Score(value={"x": float("nan")}), Score(value={"x": float("nan")})]
    reduced = min_reducer(all_nan).value
    assert isinstance(reduced, dict) and _is_nan(reduced["x"])


def test_majority_reducer_requires_more_than_half() -> None:
    correct = Score(value="C")
    incorrect = Score(value="I")
    partial = Score(value="P")

    # 2 of 3 is a majority, 1 of 3 (three-way split) is not
    assert majority_reducer([correct, correct, incorrect]).value == "C"
    assert _is_nan(majority_reducer([correct, incorrect, partial]).value)

    # an even panel that splits evenly has no majority, in either order
    assert _is_nan(majority_reducer([correct, incorrect]).value)
    assert _is_nan(majority_reducer([incorrect, correct]).value)


def test_majority_reducer_unscored_withholds_a_vote() -> None:
    # An unscored member takes its vote out of the panel without lowering the
    # bar for the rest: 2 of 3 still wins, 1 of 3 no longer does. `mode`
    # filters the unscored score out entirely, so the survivors tie and
    # Counter.most_common breaks that tie by insertion order.
    unscored = Score.unscored(metadata=dict(unscored_reason="grade_parse_failure"))
    correct = Score(value="C")
    incorrect = Score(value="I")

    assert majority_reducer([correct, unscored, correct]).value == "C"
    assert _is_nan(majority_reducer([correct, unscored, incorrect]).value)
    assert _is_nan(majority_reducer([incorrect, unscored, correct]).value)

    # the legacy reducer is unchanged, order-dependence included
    assert mode_reducer([correct, unscored, incorrect]).value == "C"
    assert mode_reducer([incorrect, unscored, correct]).value == "I"


def test_majority_reducer_records_votes_in_metadata() -> None:
    scores = [
        Score(value="C", metadata=dict(grader="a")),
        Score.unscored(
            explanation="Grade not found in model output: nope",
            metadata=dict(unscored_reason="grade_parse_failure"),
        ),
        Score(value="C"),
    ]
    reduced = majority_reducer(scores)

    assert reduced.value == "C"
    assert reduced.metadata is not None
    assert reduced.metadata["panel"] == dict(
        votes=["C", None, "C"],
        size=3,
        failures=[
            dict(
                index=1,
                reason="grade_parse_failure",
                explanation="Grade not found in model output: nope",
            )
        ],
    )
    # metadata carried over from the first score survives alongside it, and
    # annotating the reduced score doesn't reach back into the scores reduced
    assert reduced.metadata["grader"] == "a"
    assert scores[0].metadata == dict(grader="a")


def test_majority_reducer_dict_and_list_values() -> None:
    dict_scores = [
        Score(value={"cool": 1, "spicy": 1}),
        Score(value={"cool": 1, "spicy": 2}),
        Score(value={"cool": 2, "spicy": 3}),
    ]
    reduced = majority_reducer(dict_scores).value
    assert isinstance(reduced, dict)
    assert reduced["cool"] == 1  # 2 of 3
    assert _is_nan(reduced["spicy"])  # three-way split

    list_scores = [Score(value=[1, 1]), Score(value=[1, 2]), Score(value=[2, 3])]
    reduced_list = majority_reducer(list_scores).value
    assert isinstance(reduced_list, list)
    assert reduced_list[0] == 1
    assert _is_nan(reduced_list[1])


def test_majority_reducer_dict_unscored_counts_against_every_key() -> None:
    # The threshold is per key, but the total is the number of scores reduced:
    # a NaN under one key withholds a vote for that key, and a NaN at the root
    # withholds one for every key.
    scores = [
        Score(value={"a": 1, "b": 1}),
        Score(value={"a": 1, "b": float("nan")}),
        Score(value=float("nan")),
    ]
    reduced = majority_reducer(scores).value
    assert isinstance(reduced, dict)
    assert reduced["a"] == 1  # 2 of 3
    assert _is_nan(reduced["b"])  # 1 of 3


def test_majority_reducer_votes_do_not_alias_reduced_scores() -> None:
    # The recorded votes are an audit trail, so mutating one must not reach
    # back into the score it came from (and vice versa).
    scores = [Score(value={"a": 1}), Score(value={"a": 1}), Score(value={"a": 2})]
    reduced = majority_reducer(scores)
    assert reduced.metadata is not None
    votes = reduced.metadata["panel"]["votes"]

    votes[0]["a"] = 999
    assert scores[0].value == {"a": 1}

    score_value = scores[1].value
    assert isinstance(score_value, dict)
    score_value["a"] = 999
    assert votes[1] == {"a": 1}


def test_majority_reducer_all_unscored() -> None:
    scores = [Score.unscored(), Score.unscored()]
    reduced = majority_reducer(scores)
    assert _is_nan(reduced.value)
    assert reduced.metadata is not None
    assert reduced.metadata["panel"]["votes"] == [None, None]


def test_pass_at_k_insufficient_scored_epochs() -> None:
    # Regression: pass_at(k) computes over the NaN-filtered value list. When
    # filtering shrinks the valid count below k, the `total - correct < k`
    # short-circuit fired even with zero correct, reporting pass@k = 1.0.
    # With fewer than k scored epochs the estimator is undefined, so the
    # reducer should yield the unscored NaN sentinel rather than 1.0.
    scores = [
        Score(value=0.0),
        Score(value=0.0),
        Score(value=float("nan")),
        Score(value=float("nan")),
    ]
    result = pass_at(3)(scores).value
    assert _is_nan(result), f"expected NaN for <k scored epochs, got {result!r}"

    # sanity: with k scored epochs and zero correct, pass@k is 0.0
    assert pass_at(3)([Score(value=0.0)] * 4).value == 0.0


def test_pass_k_insufficient_scored_epochs() -> None:
    # pass_k mirrors pass_at: when NaN-filtering shrinks the valid count
    # below k, the estimator is undefined and the reducer yields the
    # unscored NaN sentinel rather than a spurious 0.0 from comb(c, k)=0.
    scores = [
        Score(value=1.0),
        Score(value=1.0),
        Score(value=float("nan")),
        Score(value=float("nan")),
    ]
    result = pass_k(3)(scores).value
    assert _is_nan(result), f"expected NaN for <k scored epochs, got {result!r}"

    # sanity: with k scored epochs and all correct, pass^k is 1.0
    assert pass_k(3)([Score(value=1.0)] * 3).value == 1.0


def test_validate_pass_k_reducer() -> None:
    import pytest

    from inspect_ai._util.error import PrerequisiteError
    from inspect_ai.scorer._reducer.registry import validate_reducer

    # k <= epochs: ok
    validate_reducer(5, pass_k(5))
    validate_reducer(8, pass_k(3))

    # k > epochs: raises with the reducer's logged name in the message
    with pytest.raises(PrerequisiteError, match="pass_k_5"):
        validate_reducer(3, pass_k(5))


def eval_with_reducer():
    task = Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match())
    return eval(task, model="mockllm/model", epochs=Epochs(5, max_score()))[0]


def eval_no_reducer():
    task = Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match())
    return eval(task, model="mockllm/model", epochs=Epochs(5, []))[0]


def test_reducer_by_name():
    task = Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match())
    log = eval(task, model="mockllm/model", epochs=Epochs(5, "at_least_2"))[0]
    assert log.eval.config.epochs_reducer == ["at_least_2"]


def test_pass_k_reducer_by_name():
    task = Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match())
    log = eval(task, model="mockllm/model", epochs=Epochs(5, "pass_k_2"))[0]
    assert log.eval.config.epochs_reducer == ["pass_k_2"]


def test_no_reducer():
    task = Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match())
    log = eval(task, model="mockllm/model", epochs=Epochs(5, []))[0]
    assert log.eval.config.epochs_reducer == []


def test_default_reducer():
    task = Task(dataset=[Sample(input="Say hello.", target="Hello")], scorer=match())
    log = eval(task, model="mockllm/model", epochs=4)[0]
    # the default is not recorded so that recompute can distinguish an
    # explicit reducer choice from the (per-scorer) auto-selected default
    assert log.eval.config.epochs_reducer is None


def test_eval_reducer():
    log = eval_with_reducer()
    assert log.eval.config.epochs_reducer == ["max"]


def test_score_reducer():
    log = score(eval_with_reducer(), match())
    assert log.eval.config.epochs_reducer == ["max"]

    log = score(
        eval_with_reducer(),
        match(),
        epochs_reducer=[mode_score(), mean_score()],
        action="overwrite",
    )
    assert log.eval.config.epochs_reducer == ["mode", "mean"]


def test_score_no_reducer():
    log = score(eval_no_reducer(), match())
    assert log.eval.config.epochs_reducer == []


@pytest.mark.parametrize(
    ("recorded", "requested", "reason"),
    [
        ("mean", "max", "names"),
        (None, "max", "names"),
        ([], "mean", "disabled"),
        ("at_least_2", at_least(3), "names"),
        (["mean", "max"], ["max", "mean"], "names"),
        (None, mean_score(value_to_float(correct="I")), "parameters"),
        ("mean", mean_score(value_to_float(correct="I")), "parameters"),
        (None, mean_score(value_to_float()), "parameters"),
        ("at_least_3", at_least(3, value=0.5), "parameters"),
    ],
)
def test_score_append_rejects_different_reducer_before_scoring(
    recorded: str | list[str] | None, requested: ScoreReducers, reason: str
) -> None:
    task = Task(dataset=[Sample(input="hi", target="hello")], scorer=match())
    log = eval(task, model="mockllm/model", epochs=Epochs(3, recorded))[0]
    original_header = log.eval.config.epochs_reducer
    calls: list[int] = []

    @scorer(metrics=[accuracy()])
    def counting_scorer() -> Scorer:
        async def assess(state: TaskState, target: Target) -> Score:
            calls.append(state.epoch)
            return Score(value=1)

        return assess

    with pytest.raises(ValueError, match=reason):
        score(log, counting_scorer(), epochs_reducer=requested, copy=False)

    assert calls == []
    assert log.eval.config.epochs_reducer == original_header


@pytest.mark.parametrize(
    ("recorded", "requested", "expected_accuracy"),
    [
        (None, "mean", 1 / 3),
        (["mean"], mean_score(), 1 / 3),
        (["at_least_2"], at_least(2), 0),
        (["mean", "max"], [mean_score(), max_score()], 1 / 3),
        (["min"], min_score(), 0),
    ],
)
def test_score_append_matching_reducers_survive_recompute(
    recorded: list[str] | None,
    requested: ScoreReducers,
    expected_accuracy: float,
    tmp_path: Path,
) -> None:
    @scorer(metrics=[accuracy()])
    def first_epoch_correct() -> Scorer:
        async def assess(state: TaskState, target: Target) -> Score:
            return Score(value="C" if state.epoch == 1 else "I")

        return assess

    task = Task(
        dataset=[Sample(input="hi", target="hello")], scorer=first_epoch_correct()
    )
    log = eval(task, model="mockllm/model", epochs=Epochs(3, recorded))[0]
    log = score(log, match(), epochs_reducer=requested)
    path = tmp_path / "appended.eval"
    write_eval_log(log, path)
    log = read_eval_log(path)

    assert log.eval.config.epochs_reducer == recorded
    assert log.results is not None
    scores = log.results.scores
    expected_labels = recorded if recorded is not None else [None]
    assert [row.reducer for row in scores] == expected_labels * 2
    assert scores[0].metrics["accuracy"].value == pytest.approx(expected_accuracy)
    reductions = log.reductions
    recompute_metrics(log)
    assert log.results.scores == scores
    assert log.reductions == reductions


def test_first_score_can_choose_reducer() -> None:
    task = Task(dataset=[Sample(input="hi", target="hello")])
    log = eval(task, model="mockllm/model", epochs=2)[0]
    log = score(log, match(), epochs_reducer="max")
    assert log.eval.config.epochs_reducer == ["max"]
    assert log.results is not None
    assert log.results.scores[0].reducer == "max"


def test_main_reducer():
    str_scores = [
        Score(value="I"),
        Score(value="I"),
        Score(value="I"),
        Score(value="C"),
        Score(value="C"),
    ]
    assert mean_score()(str_scores).value == 0.4


def test_main_reducer_nan():
    str_scores = [
        Score(value="I"),
        Score(value="I"),
        Score(value="I"),
        Score(value="C"),
        Score(value="C"),
        Score(value=float("nan")),
    ]
    assert mean_score()(str_scores).value == 0.4


def _test_simple_reducers_impl(include_nan: bool = False) -> None:
    simple_scores = [
        Score(value=6),
        Score(value=0),
        Score(value=0),
        Score(value=0),
        Score(value=8),
        Score(value=4),
    ]
    if include_nan:
        simple_scores.append(Score(value=float("nan")))

    assert avg_reducer(simple_scores).value == 3
    assert median_reducer(simple_scores).value == 2
    assert mode_reducer(simple_scores).value == 0
    assert max_reducer(simple_scores).value == 8
    assert min_reducer(simple_scores).value == 0
    assert at_least_3_reducer(simple_scores).value == 1
    assert at_least_4_reducer(simple_scores).value == 0
    assert pass_at_2_no_threshhold(simple_scores).value == 0.8
    assert pass_at_3_threshhold(simple_scores).value == 0.95
    assert pass_at_5_no_threshhold(simple_scores).value == 1.0
    assert pass_at_5_threshhold(simple_scores).value == 1.0
    # pass_k = comb(correct, k) / comb(total, k). For simple_scores
    # (correct=3, total=6): pass_k(2)=3/15=0.2; pass_k(3, value=2)=1/20=0.05;
    # pass_k(5,*)=0/6=0.0 since correct < k.
    assert pass_k_2_no_threshold(simple_scores).value == 0.2
    assert pass_k_3_threshold(simple_scores).value == 0.05
    assert pass_k_5_no_threshold(simple_scores).value == 0.0
    assert pass_k_5_threshold(simple_scores).value == 0.0


def _test_list_reducers_impl(include_nan: bool = False) -> None:
    list_scores = [
        Score(value=[1, 2]),
        Score(value=[4, 3]),
        Score(value=[3, 1]),
        Score(value=[1, 2]),
        Score(value=[1, 2]),
    ]
    if include_nan:
        list_scores.append(Score(value=[float("nan"), float("nan")]))

    assert avg_reducer(list_scores).value == [2, 2]
    assert median_reducer(list_scores).value == [1, 2]
    assert mode_reducer(list_scores).value == [1, 2]
    assert max_reducer(list_scores).value == [4, 3]
    assert min_reducer(list_scores).value == [1, 1]
    assert at_least_3_reducer(list_scores).value == [1, 1]
    assert at_least_4_reducer(list_scores).value == [1, 1]
    assert pass_at_2_no_threshhold(list_scores).value == [1, 1]
    assert pass_k_2_no_threshold(list_scores).value == [1, 1]


def _test_dict_reducers_impl(include_nan: bool = False) -> None:
    dict_scores = [
        Score(value={"coolness": 5, "spiciness": 1}),
        Score(value={"coolness": 4, "spiciness": 1}),
        Score(value={"coolness": 3, "spiciness": 1}),
        Score(value={"coolness": 2, "spiciness": 1}),
        Score(value={"coolness": 1, "spiciness": 21}),
    ]
    if include_nan:
        dict_scores.append(
            Score(value={"coolness": float("nan"), "spiciness": float("nan")})
        )

    assert avg_reducer(dict_scores).value == {"coolness": 3, "spiciness": 5}
    assert median_reducer(dict_scores).value == {"coolness": 3, "spiciness": 1}
    assert mode_reducer(dict_scores).value == {"coolness": 5, "spiciness": 1}
    assert max_reducer(dict_scores).value == {"coolness": 5, "spiciness": 21}
    assert min_reducer(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert at_least_3_reducer(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert at_least_4_reducer(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert at_least_5_reducer(dict_scores).value == {"coolness": 0, "spiciness": 0}
    assert pass_at_2_no_threshhold(dict_scores).value == {"coolness": 1, "spiciness": 1}
    assert pass_k_2_no_threshold(dict_scores).value == {"coolness": 1, "spiciness": 1}


def test_collect_scalar() -> None:
    scores = [Score(value=1), Score(value=0), Score(value=1)]
    assert collect_reducer(scores).value == [1, 0, 1]


def test_collect_strings() -> None:
    scores = [Score(value="a"), Score(value="b")]
    assert collect_reducer(scores).value == ["a", "b"]


def test_collect_drops_nan() -> None:
    scores = [Score(value=1), Score(value=float("nan")), Score(value=0)]
    assert collect_reducer(scores).value == [1, 0]


def test_collect_all_nan() -> None:
    scores = [Score(value=float("nan")), Score(value=float("nan"))]
    assert _is_nan(collect_reducer(scores).value)


def test_collect_lookup_by_name() -> None:
    reducer = create_reducers("collect")[0]
    assert reducer([Score(value=1), Score(value=2)]).value == [1, 2]


def test_collect_non_scalar_raises() -> None:
    for non_scalar in (Score(value={"a": 1}), Score(value=[1, 2])):
        with pytest.raises(ValueError, match="requires scalar score values"):
            collect_reducer([Score(value=1), non_scalar])


def test_collect_preserve_metadata() -> None:
    scores = [
        Score(
            value=1, answer="1", explanation="An explanation", metadata={"foo": "bar"}
        ),
        Score(
            value=0, answer="1", explanation="An explanation", metadata={"foo": "bar"}
        ),
    ]
    reduced = collect_reducer(scores)
    assert reduced.value == [1, 0]
    assert reduced.answer == "1"
    assert reduced.explanation == "An explanation"
    assert reduced.metadata == {"foo": "bar"}


def _excluded(original: Score) -> Score:
    """An operator exclusion of `original`, as a score edit records it."""
    return Score(
        value=float("nan"),
        answer=original.answer,
        explanation="excluded by operator",
        reason="excluded",
        metadata=original.metadata,
        history=[
            ScoreEdit(
                value=original.value,
                answer=original.answer,
                explanation=original.explanation,
                reason=original.reason,
                metadata=original.metadata or {},
            ),
            ScoreEdit(
                value=float("nan"),
                explanation="excluded by operator",
                reason="excluded",
                provenance=ProvenanceData(
                    timestamp=datetime.now(timezone.utc),
                    author="op",
                    reason="bad sample",
                ),
            ),
        ],
    )


def _reduce_one(scores: list[Score], reducer: ScoreReducer) -> Score:
    reduced = reduce_scores(
        [SampleScore(sample_id="a", score=score) for score in scores], reducer
    )
    assert len(reduced) == 1
    return reduced[0].score


def test_reduce_scores_drops_excluded_epochs_under_majority() -> None:
    correct = Score(value="C")
    # one of two correct epochs is not a majority unless the excluded one is dropped
    assert _reduce_one([correct, _excluded(correct)], majority_reducer).value == "C"
    # a grader failure still withholds its vote
    grader_failed = Score.unscored(reason="grader_failed")
    assert _is_nan(_reduce_one([correct, grader_failed], majority_reducer).value)
    # "excluded" with a counted value is not an exclusion and still votes
    relabelled = Score(value="I", reason="excluded")
    assert _is_nan(_reduce_one([correct, relabelled], majority_reducer).value)


def test_reduce_scores_all_excluded_skips_reducer() -> None:
    calls: list[list[Score]] = []

    @score_reducer(name="nan_as_zero")
    def nan_as_zero() -> ScoreReducer:
        def reduce(scores: list[Score]) -> Score:
            calls.append(scores)
            return Score(value=0.0)

        return reduce

    reducer = nan_as_zero()
    first = _excluded(Score(value="C", answer="a1", metadata={"epoch": 1}))
    second = _excluded(Score(value="I", answer="a2", metadata={"epoch": 2}))
    sample_scores = [
        SampleScore(sample_id="a", score=first),
        SampleScore(sample_id="a", score=second),
        SampleScore(sample_id="b", score=Score(value="C")),
        SampleScore(sample_id="b", score=Score(value="C")),
    ]

    reduced = reduce_scores(sample_scores, reducer)
    assert len(calls) == 1  # sample b only
    by_id = {r.sample_id: r.score for r in reduced}
    assert _is_nan(by_id["a"].value)
    assert by_id["a"].reason == "excluded"
    assert by_id["a"].answer == "a1"
    assert by_id["a"].metadata == {"epoch": 1}
    assert by_id["a"].history == []
    assert first.history != []  # the sample's own score is not modified

    eval_scores, _ = compute_eval_scores_for_views(
        sample_scores,
        [accuracy()],
        "match",
        ScorerInfo(name="match", metrics=[accuracy()]),
        [reducer],
    )
    assert eval_scores[0].scored_samples == 1
    assert eval_scores[0].unscored_samples == 1


def test_reduce_scores_excluded_epoch_sample_metadata_matches_removal() -> None:
    # solver-written sample metadata can differ per epoch; excluding an epoch
    # must reduce like removing it, so the metadata comes from a kept epoch
    first = SampleScore(
        sample_id="a",
        sample_metadata={"category": "refusal"},
        score=_excluded(Score(value="I")),
    )
    kept = SampleScore(
        sample_id="a", sample_metadata={"category": "success"}, score=Score(value="C")
    )
    other = SampleScore(
        sample_id="b", sample_metadata={"category": "success"}, score=Score(value="I")
    )

    excluded = reduce_scores([first, kept, other], majority_reducer)
    removed = reduce_scores([kept, other], majority_reducer)
    assert excluded == removed
    assert excluded[0].sample_metadata == {"category": "success"}

    def grouped_metrics(sample_scores: list[SampleScore]) -> dict[str, Any]:
        metric = grouped(accuracy(), "category")
        eval_scores, _ = compute_eval_scores_for_views(
            sample_scores,
            [metric],
            "match",
            ScorerInfo(name="match", metrics=[metric]),
            [majority_reducer],
        )
        return {k: v.value for k, v in eval_scores[0].metrics.items()}

    assert grouped_metrics([first, kept, other]) == grouped_metrics([kept, other])

    # every epoch excluded: the metadata of the first epoch is kept
    all_excluded = reduce_scores(
        [first, first.model_copy(update={"sample_metadata": {"category": "x"}})],
        majority_reducer,
    )
    assert all_excluded[0].sample_metadata == {"category": "refusal"}


@pytest.mark.parametrize(
    "reducer",
    [avg_reducer, median_reducer, max_reducer, min_reducer, mode_reducer],
    ids=["mean", "median", "max", "min", "mode"],
)
def test_reduce_scores_excluded_epoch_matches_kept_only(
    reducer: ScoreReducer,
) -> None:
    excluded = _excluded(
        Score(
            value=0,
            answer="wrong",
            explanation="first epoch",
            reason="refusal",
            metadata={"epoch": 1},
        )
    )
    kept = Score(
        value=1,
        answer="right",
        explanation="second epoch",
        reason="no_response",
        metadata={"epoch": 2},
    )
    with_excluded = _reduce_one([excluded, kept], reducer)
    kept_only = _reduce_one([kept], reducer)
    assert with_excluded == kept_only
    assert with_excluded.metadata == {"epoch": 2}
    assert with_excluded.answer == "right"
    assert with_excluded.explanation == "second epoch"
    assert with_excluded.reason == "no_response"


def test_recompute_drops_excluded_epoch() -> None:
    task = Task(
        dataset=[Sample(id="a", input="hi", target="mockllm")], scorer=includes()
    )
    log = eval(task, model="mockllm/model", epochs=Epochs(2, "majority"))[0]
    assert log.results is not None
    assert log.results.scores[0].metrics["accuracy"].value == 1.0

    edit_score(
        log,
        "a",
        "includes",
        ScoreEdit(
            value=float("nan"),
            reason="excluded",
            provenance=ProvenanceData(
                timestamp=datetime.now(timezone.utc), author="op", reason="bad sample"
            ),
        ),
        epoch=2,
    )

    assert log.results.scores[0].metrics["accuracy"].value == 1.0
    assert log.results.scores[0].unscored_samples == 0
    assert log.reductions is not None
    assert log.reductions[0].samples[0].value == "C"


def _is_nan(x: Any) -> bool:
    return isinstance(x, float) and np.isnan(x)


@pytest.mark.parametrize("log_ext", ["eval", "json"])
@pytest.mark.parametrize(
    (
        "epochs_reducer",
        "expected_config_reducer",
        "expected_score_reducer",
        "expected_effective",
    ),
    [
        (None, None, None, "mean"),
        ([], [], None, None),
        (["mean"], ["mean"], "mean", "mean"),
    ],
    ids=["omitted", "disabled", "explicit_mean"],
)
def test_effective_epoch_reducer_precomputed_header_only(
    tmp_path: Path,
    log_ext: str,
    epochs_reducer: list[str] | None,
    expected_config_reducer: list[str] | None,
    expected_score_reducer: str | None,
    expected_effective: str | None,
) -> None:
    scores_path = tmp_path / "scores.json"
    scores_path.write_text('[{"id": "s1", "value": 1.0}]')

    task = Task(dataset=[Sample(id="s1", input="hi", target="hello")])
    log = eval(task, model="mockllm/model", epochs=5)[0]
    log = score(
        log,
        precomputed_scores(str(scores_path), metrics=[mean()]),
        epochs_reducer=epochs_reducer,
    )

    log_path = tmp_path / f"scored.{log_ext}"
    write_eval_log(log, log_path)
    header = read_eval_log(log_path, header_only=True)

    # Stored fields are preserved across round-trip without rewriting defaults.
    assert header.eval.config.epochs_reducer == expected_config_reducer
    resolved = headline_metric(header)
    assert resolved is not None
    assert resolved.score.reducer == expected_score_reducer

    assert effective_epoch_reducer(header, resolved.score) == EffectiveEpochReducer(
        reducer=expected_effective, epochs=5
    )


@pytest.mark.parametrize("epochs", [None, 1, 5])
def test_effective_epoch_reducer_epoch_counts(
    tmp_path: Path, epochs: int | None
) -> None:
    task = Task(dataset=[Sample(id="s1", input="hi", target="hello")], scorer=match())
    log = eval(task, model="mockllm/model", epochs=epochs)[0]
    log_path = tmp_path / "run.eval"
    write_eval_log(log, log_path)
    header = read_eval_log(log_path, header_only=True)

    resolved = headline_metric(header)
    assert resolved is not None
    assert effective_epoch_reducer(header, resolved.score) == EffectiveEpochReducer(
        reducer="mean", epochs=epochs or 1
    )


def test_effective_epoch_reducer_multiple_reducers(tmp_path: Path) -> None:
    task = Task(dataset=[Sample(id="s1", input="hi", target="hello")], scorer=match())
    log = eval(
        task,
        model="mockllm/model",
        epochs=Epochs(4, [mode_score(), max_score()]),
    )[0]
    log_path = tmp_path / "multi.eval"
    write_eval_log(log, log_path)
    header = read_eval_log(log_path, header_only=True)

    assert header.results is not None
    assert [effective_epoch_reducer(header, s) for s in header.results.scores] == [
        EffectiveEpochReducer(reducer="mode", epochs=4),
        EffectiveEpochReducer(reducer="max", epochs=4),
    ]


@pytest.mark.parametrize(
    ("epochs_reducer", "expected_reduced"),
    [
        (None, "mean"),
        ("max", "max"),
    ],
    ids=["omitted", "explicit_max"],
)
def test_effective_epoch_reducer_mixed_metrics(
    tmp_path: Path, epochs_reducer: str | None, expected_reduced: str
) -> None:
    @metric(scores="unreduced")
    def unreduced_mean() -> Metric:
        def compute(scores: list[SampleScore]) -> float:
            return float(np.mean([s.score.as_float() for s in scores]))

        return compute

    @scorer(metrics=[mean(), unreduced_mean()])
    def mixed_scorer() -> Scorer:
        async def assess(state: TaskState, target: Target) -> Score:
            return Score(value=float(state.epoch))

        return assess

    task = Task(
        dataset=[Sample(id="s1", input="hi", target="hello")], scorer=mixed_scorer()
    )
    log = eval(
        task,
        model="mockllm/model",
        epochs=Epochs(3, epochs_reducer) if epochs_reducer is not None else 3,
    )[0]
    log_path = tmp_path / "mixed.eval"
    write_eval_log(log, log_path)
    header = read_eval_log(log_path, header_only=True)

    assert header.results is not None
    assert len(header.results.scores) == 2
    by_stored_reducer = {s.reducer: s for s in header.results.scores}
    assert effective_epoch_reducer(
        header, by_stored_reducer[expected_reduced]
    ) == EffectiveEpochReducer(reducer=expected_reduced, epochs=3)
    assert effective_epoch_reducer(
        header, by_stored_reducer[None]
    ) == EffectiveEpochReducer(reducer=None, epochs=3)


def test_effective_epoch_reducer_all_unreduced_metrics(tmp_path: Path) -> None:
    @metric(scores="unreduced")
    def only_unreduced() -> Metric:
        def compute(scores: list[SampleScore]) -> float:
            return float(np.mean([s.score.as_float() for s in scores]))

        return compute

    @scorer(metrics=[only_unreduced()])
    def unreduced_only_scorer() -> Scorer:
        async def assess(state: TaskState, target: Target) -> Score:
            return Score(value=float(state.epoch))

        return assess

    task = Task(
        dataset=[Sample(id="s1", input="hi", target="hello")],
        scorer=unreduced_only_scorer(),
    )
    log = eval(task, model="mockllm/model", epochs=3)[0]
    log_path = tmp_path / "unreduced_only.eval"
    write_eval_log(log, log_path)
    header = read_eval_log(log_path, header_only=True)

    resolved = headline_metric(header)
    assert resolved is not None
    assert resolved.score.reducer is None
    assert effective_epoch_reducer(header, resolved.score) == EffectiveEpochReducer(
        reducer=None, epochs=3
    )


def test_effective_epoch_reducer_unregistered_unreduced_metric() -> None:
    score_entry = EvalScore(
        name="custom",
        scorer="custom",
        reducer=None,
        scored_samples=10,
        unscored_samples=0,
        metrics={
            "unregistered_metric": EvalMetric(name="unregistered_metric", value=0.5)
        },
    )
    log = EvalLog(
        eval=EvalSpec(
            created="2026-01-01T00:00:00Z",
            task="t",
            model="mockllm/model",
            dataset=EvalDataset(samples=2),
            config=EvalConfig(epochs=5),
        ),
        results=EvalResults(
            total_samples=10, completed_samples=10, scores=[score_entry]
        ),
    )

    assert effective_epoch_reducer(log, score_entry) == EffectiveEpochReducer(
        reducer=None, epochs=5
    )
