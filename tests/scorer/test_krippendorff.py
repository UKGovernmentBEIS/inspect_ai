import math
from pathlib import Path
from unittest.mock import patch

import pytest

from inspect_ai import Epochs, Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import read_eval_log, recompute_metrics
from inspect_ai.scorer import (
    Score,
    Scorer,
    Target,
    krippendorff_alpha,
    mean,
    multi_scorer,
    scorer,
    value_to_float,
)
from inspect_ai.scorer._metric import SampleScore
from inspect_ai.scorer._metrics.krippendorff import KrippendorffLevel
from inspect_ai.solver import TaskState


def _nominal_warning_emitted(mock_logger) -> bool:
    return any(
        call.args and "nominal level applied to numeric data" in call.args[0]
        for call in mock_logger.warning.call_args_list
    )


def _mixed_types_warning_emitted(mock_logger) -> bool:
    return any(
        call.args and "mix string and non-string ratings" in call.args[0]
        for call in mock_logger.warning.call_args_list
    )


def _sample_scores(units):
    return [SampleScore(score=Score(value=u)) for u in units]


# ---------------------------------------------------------------------------
# nominal
# ---------------------------------------------------------------------------


def test_krippendorff_perfect_agreement():
    alpha = krippendorff_alpha()
    assert alpha(_sample_scores([[1, 1, 1], [0, 0, 0], [1, 1, 1]])) == 1.0


def test_krippendorff_systematic_disagreement():
    # 4 samples, 2 judges, judges always disagree, overall counts balanced.
    # D_o = 1.0, D_e = 4/7, alpha = 1 - 7/4 = -0.75
    alpha = krippendorff_alpha()
    assert alpha(_sample_scores([[0, 1], [0, 1], [1, 0], [1, 0]])) == -0.75


def test_krippendorff_known_value():
    # 4 samples x 3 raters; one off-rating in the last sample.
    # D_o = 1/6, D_e = 70/132, alpha = 1 - 132/420 = 0.685714...
    alpha = krippendorff_alpha()
    result = alpha(_sample_scores([[1, 1, 1], [0, 0, 0], [1, 1, 1], [0, 0, 1]]))
    assert math.isclose(result, 1.0 - 132.0 / 420.0, rel_tol=0, abs_tol=1e-12)


def test_krippendorff_two_judge_perfect_agreement():
    alpha = krippendorff_alpha()
    assert alpha(_sample_scores([["a", "a"], ["b", "b"], ["c", "c"]])) == 1.0


def test_krippendorff_empty_returns_nan():
    assert math.isnan(krippendorff_alpha()([]))


def test_krippendorff_all_identical_values_returns_one():
    # When every rating is the same value, D_e = 0 (nothing to disagree about).
    # The metric should return 1.0 via the d_e == 0 / d_o == 0 special case
    # rather than nan from a 0/0 division.
    alpha = krippendorff_alpha()
    assert alpha(_sample_scores([[5, 5], [5, 5], [5, 5]])) == 1.0


def test_krippendorff_skips_non_sequence_values():
    alpha = krippendorff_alpha()
    scores = [
        SampleScore(score=Score(value=1)),
        SampleScore(score=Score(value=[1, 1, 1])),
        SampleScore(score=Score(value=[0, 0, 0])),
    ]
    assert alpha(scores) == 1.0


def test_krippendorff_uneven_raters():
    # Sample 1: 3 raters; Sample 2: 2 raters.
    # D_o = 2/5 = 0.4, D_e = 0.6, alpha = 1/3.
    alpha = krippendorff_alpha()
    result = alpha(_sample_scores([[1, 1, 0], [0, 0]]))
    assert math.isclose(result, 1.0 / 3.0, rel_tol=0, abs_tol=1e-12)


@pytest.mark.parametrize("level", ["nominal", "ordinal", "interval"])
def test_krippendorff_ignores_nan_ratings(level: KrippendorffLevel):
    # A NaN rating (an unscored judge) is left out at every level.
    base = [[1, 2, 3], [2, 2, 3], [1, 1, 3]]
    alpha = krippendorff_alpha(level=level)
    expected = alpha(_sample_scores(base + [[1, 3]]))
    assert isinstance(expected, float) and not math.isnan(expected)
    assert alpha(_sample_scores(base + [[1, float("nan"), 3]])) == expected


@pytest.mark.parametrize("level", ["nominal", "ordinal", "interval"])
def test_krippendorff_skips_unit_with_fewer_than_two_ratings_after_nan(
    level: KrippendorffLevel,
):
    nan = float("nan")
    alpha = krippendorff_alpha(level=level)
    base = [[1, 2], [1, 1]]
    expected = alpha(_sample_scores(base))
    # The same NaN object twice must not count as agreement.
    assert alpha(_sample_scores([[nan, nan]] + base)) == expected
    assert alpha(_sample_scores([[nan, 2]] + base)) == expected


def test_krippendorff_nominal_nan_unit_not_counted_as_agreement():
    nan = float("nan")
    alpha = krippendorff_alpha()
    assert alpha(_sample_scores([[nan, nan], ["a", "b"], ["a", "a"]])) == alpha(
        _sample_scores([["a", "b"], ["a", "a"]])
    )


# ---------------------------------------------------------------------------
# interval
# ---------------------------------------------------------------------------


def test_krippendorff_interval_known_value():
    # values [1,2,3,4,1,1] across 3 samples of 2 raters each.
    # D_o = 2/3, D_e = 16/5, alpha = 19/24
    alpha = krippendorff_alpha(level="interval")
    result = alpha(_sample_scores([[1.0, 2.0], [3.0, 4.0], [1.0, 1.0]]))
    assert math.isclose(result, 19.0 / 24.0, rel_tol=0, abs_tol=1e-12)


def test_krippendorff_interval_coerces_int_to_float():
    alpha = krippendorff_alpha(level="interval")
    assert alpha(_sample_scores([[1, 1], [2, 2], [3, 3]])) == 1.0


def test_krippendorff_interval_with_to_float_for_strings():
    alpha = krippendorff_alpha(level="interval", to_float=value_to_float())
    assert alpha(_sample_scores([["C", "C"], ["I", "I"]])) == 1.0


def test_krippendorff_interval_non_numeric_raises_only_when_scored():
    # A sub-2-rating sample is skipped before coercion, so its non-numeric value never raises.
    alpha = krippendorff_alpha(level="interval")
    with pytest.raises(ValueError, match="non-numeric rating"):
        alpha(_sample_scores([["low", "low"], ["high", "high"]]))

    scores = [
        SampleScore(score=Score(value=["n/a"])),
        SampleScore(score=Score(value=[1.0, 2.0])),
        SampleScore(score=Score(value=[3.0, 4.0])),
    ]
    assert math.isclose(alpha(scores), 0.7, rel_tol=0, abs_tol=1e-12)


# ---------------------------------------------------------------------------
# ordinal
# ---------------------------------------------------------------------------


def test_krippendorff_ordinal_known_value():
    # 3 samples x 2 raters on a 1-5 Likert scale.
    # Marginal counts: {1: 2, 3: 1, 4: 1, 5: 2}.
    # D_o = 1/3, D_e = 33/5, alpha = 1 - 5/99 = 94/99.
    alpha = krippendorff_alpha(level="ordinal")
    result = alpha(_sample_scores([[1, 1], [3, 4], [5, 5]]))
    assert math.isclose(result, 94.0 / 99.0, rel_tol=0, abs_tol=1e-12)


def test_krippendorff_ordinal_perfect_agreement():
    alpha = krippendorff_alpha(level="ordinal")
    assert alpha(_sample_scores([[1, 1, 1], [3, 3, 3], [5, 5, 5]])) == 1.0


def test_krippendorff_ordinal_diverges_from_interval_on_skewed_data():
    # Skewed distribution (heavy at 4-5, sparse at 1) — ordinal and interval
    # weight the (1 vs 5) and (4 vs 5) disagreements differently.
    data = [[1, 1, 5], [5, 5, 5], [4, 5, 5], [4, 4, 5]]
    ordinal = krippendorff_alpha(level="ordinal")(_sample_scores(data))
    interval = krippendorff_alpha(level="interval")(_sample_scores(data))
    assert not math.isclose(ordinal, interval, rel_tol=0, abs_tol=0.05)


def test_krippendorff_ordinal_with_to_float_for_text_categories():
    ordering = {"low": 0.0, "medium": 1.0, "high": 2.0}
    alpha = krippendorff_alpha(level="ordinal", to_float=lambda v: ordering[v])
    data = [["low", "low"], ["medium", "medium"], ["high", "high"]]
    assert alpha(_sample_scores(data)) == 1.0


def test_krippendorff_ordinal_text_without_to_float_raises():
    alpha = krippendorff_alpha(level="ordinal")
    with pytest.raises(ValueError, match="non-numeric rating"):
        alpha(_sample_scores([["low", "low"], ["high", "high"]]))


@pytest.mark.parametrize("level", ["ordinal", "interval"])
@pytest.mark.parametrize(
    "data",
    [
        [["C", "C"], ["I", "P"], ["P", "P"], ["N", "C"]],
        [["1", "2"], ["4", "4"], ["5", "3.5"]],
        [["yes", "no"], ["True", "true"], ["no", "false"]],
    ],
)
def test_krippendorff_known_string_labels_use_value_to_float(
    level: KrippendorffLevel, data: list[list[str]]
):
    expected = krippendorff_alpha(level=level, to_float=value_to_float())
    actual = krippendorff_alpha(level=level)
    assert actual(_sample_scores(data)) == expected(_sample_scores(data))


# ---------------------------------------------------------------------------
# footgun mitigations
# ---------------------------------------------------------------------------


def test_krippendorff_nominal_on_numeric_warns():
    alpha = krippendorff_alpha()
    with patch("inspect_ai.scorer._metrics.krippendorff.logger") as mock_logger:
        alpha(_sample_scores([[1, 1], [3, 3], [5, 5]]))
    assert _nominal_warning_emitted(mock_logger)


def test_krippendorff_nominal_on_binary_does_not_warn():
    alpha = krippendorff_alpha()
    with patch("inspect_ai.scorer._metrics.krippendorff.logger") as mock_logger:
        alpha(_sample_scores([[0, 1], [1, 1], [0, 0]]))
    assert not _nominal_warning_emitted(mock_logger)


def test_krippendorff_nominal_on_strings_does_not_warn():
    alpha = krippendorff_alpha()
    with patch("inspect_ai.scorer._metrics.krippendorff.logger") as mock_logger:
        alpha(_sample_scores([["a", "a"], ["b", "b"], ["c", "c"]]))
    assert not _nominal_warning_emitted(mock_logger)


def test_krippendorff_nominal_compares_labels_exactly():
    # 1 and "1" are different categories; 1, 1.0 and True are the same
    alpha = krippendorff_alpha()
    assert alpha(_sample_scores([[1, "1", 1.0], [0, 0, 0]])) == alpha(
        _sample_scores([["a", "b", "a"], ["c", "c", "c"]])
    )
    assert alpha(_sample_scores([[1, True, 1.0], [0, 0, 0]])) == 1.0
    assert alpha(_sample_scores([["Yes", "yes"], ["no", "no"]])) < 1.0


@pytest.mark.parametrize(
    "data", [[[1, "1", 1.0], [0, 0, 0]], [["C", True], ["I", "I"]]]
)
def test_krippendorff_nominal_on_mixed_types_warns(data):
    alpha = krippendorff_alpha()
    with patch("inspect_ai.scorer._metrics.krippendorff.logger") as mock_logger:
        alpha(_sample_scores(data))
    assert _mixed_types_warning_emitted(mock_logger)


@pytest.mark.parametrize(
    "data", [[["a", "b"], ["b", "b"]], [[1, True], [0, 0]], [["a", "a"], [1, 1]]]
)
def test_krippendorff_nominal_on_one_type_per_sample_does_not_warn(data):
    alpha = krippendorff_alpha()
    with patch("inspect_ai.scorer._metrics.krippendorff.logger") as mock_logger:
        alpha(_sample_scores(data))
    assert not _mixed_types_warning_emitted(mock_logger)


@pytest.mark.parametrize("level", ["ordinal", "interval"])
def test_krippendorff_lowercase_grades_without_to_float_raise(
    level: KrippendorffLevel,
):
    # value_to_float() matches "C"/"I" exactly, so lowercase grades are unknown
    with pytest.raises(ValueError, match="non-numeric rating 'c'"):
        krippendorff_alpha(level=level)(_sample_scores([["c", "i"], ["i", "i"]]))


def test_krippendorff_invalid_level_raises():
    with pytest.raises(ValueError, match="unsupported level"):
        krippendorff_alpha(level="ratio")


# ---------------------------------------------------------------------------
# multi_scorer(reducer="collect") panel in an eval
# ---------------------------------------------------------------------------

_PANEL_LABELS = {
    1: ["safe", "safe", "safe"],
    2: ["unsafe", "unsafe", "unsafe"],
    3: ["safe", "unsafe", "safe"],
    4: ["unsafe", "unsafe", "unsafe"],
}


@scorer(metrics=[])
def _panel_judge(index: int, fail_sample: int | None = None) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        if state.sample_id == fail_sample and state.epoch == 2:
            return Score.unscored(reason="scoring_failed")
        return Score(value=_PANEL_LABELS[int(state.sample_id)][index])

    return score


@scorer(metrics=[krippendorff_alpha()])
def _panel(fail_sample: int | None = None) -> Scorer:
    return multi_scorer(
        [_panel_judge(0), _panel_judge(1), _panel_judge(2, fail_sample)], "collect"
    )


def _panel_task(fail_sample: int | None = None) -> Task:
    return Task(
        dataset=[Sample(input="q", target="t", id=id) for id in _PANEL_LABELS],
        scorer=_panel(fail_sample),
    )


def test_krippendorff_panel_keeps_string_labels():
    log = eval(_panel_task(), model="mockllm/model", display="none")[0]
    assert log.status == "success"
    assert log.results is not None
    # krippendorff 0.9.0 package, nominal, safe=0 and unsafe=1
    actual = log.results.scores[0].metrics["krippendorff_alpha"].value
    assert actual == pytest.approx(0.6857142857142857)


@pytest.mark.parametrize("epochs", [2, Epochs(2, "mean")])
def test_krippendorff_panel_with_epochs_and_unscored_judge(epochs: int | Epochs):
    log = eval(
        _panel_task(fail_sample=1),
        epochs=epochs,
        model="mockllm/model",
        display="none",
    )[0]
    assert log.status == "success", log.error
    assert log.results is not None
    # each epoch is a unit; sample 1's second epoch has two ratings
    # (krippendorff 0.9.0 package on those 8 units, the missing rating as nan)
    actual = log.results.scores[0].metrics["krippendorff_alpha"].value
    assert actual == pytest.approx(0.6507936507936508)


_GRADES = {
    1: ["C", "C", "P"],
    2: ["I", "I", "I"],
    3: ["C", "P", "I"],
    4: ["P", "C", "C"],
}


@scorer(metrics=[])
def _grade_judge(index: int) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=_GRADES[int(state.sample_id)][index])

    return score


@pytest.mark.parametrize("level", ["ordinal", "interval"])
def test_krippendorff_panel_orders_grades_without_to_float(level: KrippendorffLevel):
    # model_graded_qa() judges return C/P/I; read unreduced, they still need an order
    task = Task(
        dataset=[Sample(input="q", target="t", id=id) for id in _GRADES],
        scorer=multi_scorer([_grade_judge(i) for i in range(3)], "collect"),
        metrics=[krippendorff_alpha(level=level)],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.status == "success", log.error
    assert log.results is not None
    expected = krippendorff_alpha(level=level, to_float=value_to_float())(
        _sample_scores(_GRADES.values())
    )
    actual = log.results.scores[0].metrics["krippendorff_alpha"].value
    assert actual == pytest.approx(expected)


_ORDER_LABELS = ("I", "P", "C")
_ORDER_UNSCORED = {(1, 0), (2, 2)}


@scorer(metrics=[])
def _order_judge(index: int) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        if (state.epoch, index) in _ORDER_UNSCORED:
            return Score.unscored(reason="scoring_failed")
        return Score(value=_ORDER_LABELS[index])

    return score


@pytest.mark.parametrize("order", [(0, 1, 2), (0, 2, 1)])
def test_krippendorff_panel_does_not_depend_on_judge_order(order: tuple[int, ...]):
    task = Task(
        dataset=[Sample(input="q", target="t")],
        scorer=multi_scorer([_order_judge(i) for i in order], "collect"),
        metrics=[krippendorff_alpha()],
    )
    log = eval(task, epochs=2, model="mockllm/model", display="none")[0]
    assert log.status == "success", log.error
    assert log.results is not None
    # epoch 1 is rated by judges 1 and 2, epoch 2 by judges 0 and 1
    expected = krippendorff_alpha()(_sample_scores([["P", "C"], ["I", "P"]]))
    assert expected == pytest.approx(-0.2)
    actual = log.results.scores[0].metrics["krippendorff_alpha"].value
    assert actual == pytest.approx(expected)


def _metric_value(log, name: str) -> float:
    assert log.results is not None
    entries = [s for s in log.results.scores if name in s.metrics]
    assert len(entries) == 1
    return entries[0].metrics[name].value


@scorer(metrics=[])
def _epoch_judge(index: int) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        panels = ([0, 0, 1], [0, 1, 1])
        return Score(value=panels[state.epoch - 1][index])

    return score


def test_krippendorff_recompute_after_log_round_trip(tmp_path: Path) -> None:
    task = Task(
        dataset=[Sample(input="q", target="t")],
        scorer=multi_scorer([_epoch_judge(i) for i in range(3)], "collect"),
        metrics=[krippendorff_alpha()],
    )
    log = eval(
        task, epochs=2, model="mockllm/model", display="none", log_dir=str(tmp_path)
    )[0]
    assert log.status == "success", log.error
    expected = pytest.approx(-1 / 9)
    assert _metric_value(log, "krippendorff_alpha") == expected

    saved = read_eval_log(log.location)
    assert _metric_value(saved, "krippendorff_alpha") == expected
    recompute_metrics(saved)
    assert _metric_value(saved, "krippendorff_alpha") == expected

    assert saved.samples is not None
    first = next(s for s in saved.samples if s.epoch == 1)
    assert first.scores is not None
    (panel,) = first.scores.values()
    assert panel.value == [0, 0, 1]
    panel.value = [0, 0, 0]
    recompute_metrics(saved)
    assert _metric_value(saved, "krippendorff_alpha") == pytest.approx(3 / 8)


def test_krippendorff_panel_with_reduced_metric_has_two_result_entries():
    # krippendorff_alpha() reads unreduced scores and mean() reduced ones, so the
    # results have one entry for each, even at epochs=1 (as frequency() + mean())
    task = Task(
        dataset=[Sample(input="q", target="t", id=id) for id in _GRADES],
        scorer=multi_scorer([_grade_judge(i) for i in range(3)], "collect"),
        metrics=[krippendorff_alpha(), mean()],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.status == "success", log.error
    assert log.results is not None
    assert len(log.results.scores) == 2
    by_reducer = {s.reducer: set(s.metrics) for s in log.results.scores}
    assert by_reducer == {"mean": {"mean"}, None: {"krippendorff_alpha"}}
    assert _metric_value(log, "krippendorff_alpha") == pytest.approx(
        krippendorff_alpha()(_sample_scores(_GRADES.values()))
    )


@scorer(metrics=[])
def _level_judge(index: int) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=["low", "high"][(int(state.sample_id) + index) % 2])

    return score


def test_krippendorff_panel_unknown_ordinal_labels_end_eval_with_error():
    # without to_float, "low"/"high" have no order; on main epoch reduction
    # mapped both to 0.0 and the eval succeeded
    task = Task(
        dataset=[Sample(input="q", target="t", id=id) for id in (1, 2, 3)],
        scorer=multi_scorer([_level_judge(i) for i in range(2)], "collect"),
        metrics=[krippendorff_alpha(level="ordinal")],
    )
    log = eval(task, model="mockllm/model", display="none")[0]
    assert log.status == "error"
    assert log.results is None
    assert log.error is not None
    assert "non-numeric rating" in log.error.message
    assert "to_float" in log.error.message


# ---------------------------------------------------------------------------
# missing (NaN) ratings
# ---------------------------------------------------------------------------

NAN = float("nan")


@pytest.mark.parametrize("level", ["nominal", "ordinal", "interval"])
def test_krippendorff_nan_rating_is_missing(level):
    # every non-missing rating agrees, so alpha is 1.0 at every level
    alpha = krippendorff_alpha(level=level)
    units = [[1.0, 1.0, NAN], [2.0, 2.0, 2.0], [3.0, 3.0, 3.0], [1.0, 1.0, 1.0]]
    assert alpha(_sample_scores(units)) == 1.0


@pytest.mark.parametrize("level", ["nominal", "ordinal", "interval"])
def test_krippendorff_nan_rating_matches_omitting_it(level):
    alpha = krippendorff_alpha(level=level)
    with_nan = alpha(_sample_scores([[1, 1, 0, NAN], [0, NAN, 0], [2, 1]]))
    without = alpha(_sample_scores([[1, 1, 0], [0, 0], [2, 1]]))
    assert math.isclose(with_nan, without, rel_tol=0, abs_tol=1e-12)


def test_krippendorff_nominal_string_labels_with_nan():
    alpha = krippendorff_alpha()
    units = [["C", "C", NAN], ["I", "I", "I"], ["C", "C", "C"], ["I", "I", "I"]]
    assert alpha(_sample_scores(units)) == 1.0


@pytest.mark.parametrize("level", ["ordinal", "interval"])
def test_krippendorff_to_float_returning_nan_is_missing(level):
    def skip_noanswer(value):
        return NAN if value == "N" else value_to_float()(value)

    alpha = krippendorff_alpha(level=level, to_float=skip_noanswer)
    units = [["C", "C", "N"], ["I", "I", "I"], ["C", "C", "C"], ["I", "I", "I"]]
    assert alpha(_sample_scores(units)) == 1.0


@pytest.mark.parametrize("level", ["nominal", "ordinal", "interval"])
def test_krippendorff_unit_with_fewer_than_two_valid_ratings_is_skipped(level):
    alpha = krippendorff_alpha(level=level)
    with patch("inspect_ai.scorer._metrics.krippendorff.logger") as mock_logger:
        result = alpha(_sample_scores([[1.0, NAN, NAN], [2.0, 2.0], [3.0, 3.0]]))
    assert result == 1.0
    assert any(
        "fewer than 2 non-missing ratings" in call.args[0]
        for call in mock_logger.warning.call_args_list
    )


@pytest.mark.parametrize("level", ["nominal", "ordinal", "interval"])
def test_krippendorff_all_ratings_missing_returns_nan(level):
    alpha = krippendorff_alpha(level=level)
    assert math.isnan(alpha(_sample_scores([[NAN, NAN], [NAN, NAN]])))


def test_krippendorff_sub_two_after_raw_nan_skips_before_coercion():
    alpha = krippendorff_alpha(level="interval")
    scores = _sample_scores([["n/a", NAN], [1.0, 2.0], [3.0, 4.0]])
    assert math.isclose(alpha(scores), 0.7, rel_tol=0, abs_tol=1e-12)


@pytest.mark.parametrize("level", ["ordinal", "interval"])
def test_krippendorff_sub_two_after_to_float_nan_is_skipped(level):
    def skip_noanswer(value):
        return NAN if value == "N" else value_to_float()(value)

    alpha = krippendorff_alpha(level=level, to_float=skip_noanswer)
    units = [["C", "N"], ["I", "I"], ["C", "C"]]
    assert alpha(_sample_scores(units)) == 1.0
