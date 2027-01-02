"""Tests for perplexity scorer and metrics."""

import logging
import math
from pathlib import Path
from typing import cast

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai import Epochs, Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    HeadlineMetric,
    edit_score,
    read_eval_log,
    recompute_metrics,
    write_eval_log,
)
from inspect_ai.model._model_output import Logprob, Logprobs
from inspect_ai.scorer import Scorer, mean, scorer, target_perplexity
from inspect_ai.scorer._metric import (
    Metric,
    MetricProtocol,
    SampleScore,
    Score,
    ScoreEdit,
    metric_create,
    metric_scores,
)
from inspect_ai.scorer._metrics.perplexity import (
    perplexity_per_seq,
    perplexity_per_token,
)
from inspect_ai.scorer._perplexity import perplexity
from inspect_ai.scorer._target import Target
from inspect_ai.solver import Generate, Solver, TaskState, solver


def _task_state_with_prompt_logprobs(
    prompt_logprobs: list[Logprob] | None,
) -> TaskState:
    """Create a TaskState with prompt logprobs on the first choice."""
    state = simple_task_state(model_output="test output")
    state.output.choices[0].prompt_logprobs = (
        Logprobs(content=prompt_logprobs) if prompt_logprobs is not None else None
    )
    return state


# -- Scorer tests --


@pytest.mark.anyio
async def test_perplexity_scorer_basic() -> None:
    """Scorer computes correct NLL from prompt logprobs."""
    prompt_lps = [
        Logprob(token="Hello", logprob=-1.0),
        Logprob(token="world", logprob=-2.0),
        Logprob(token="!", logprob=-0.5),
    ]
    state = _task_state_with_prompt_logprobs(prompt_lps)
    scorer = perplexity()

    result = await scorer(state, Target(["unused"]))
    assert result is not None

    expected_nll = -(-1.0 + -2.0 + -0.5) / 3
    assert result.as_float() == pytest.approx(expected_nll)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 3
    assert result.metadata["sum_log_probs"] == pytest.approx(-3.5)
    assert result.metadata["perplexity"] == pytest.approx(math.exp(expected_nll))


@pytest.mark.anyio
async def test_perplexity_scorer_overflowing_nll_records_infinite_perplexity() -> None:
    """An NLL beyond exp()'s range scores with infinite perplexity instead of raising."""
    prompt_lps = [Logprob(token="x", logprob=-10000.0)]
    state = _task_state_with_prompt_logprobs(prompt_lps)
    scorer = perplexity()

    result = await scorer(state, Target(["unused"]))

    assert result is not None
    assert result.as_float() == pytest.approx(10000.0)
    assert result.metadata is not None
    assert result.metadata["perplexity"] == float("inf")
    assert "perplexity: inf" in (result.explanation or "")


@pytest.mark.anyio
async def test_perplexity_scorer_no_logprobs() -> None:
    """Scorer returns NaN when no prompt logprobs are available."""
    state = simple_task_state(model_output="test")
    scorer = perplexity()
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert math.isnan(result.as_float())
    assert "No prompt logprobs" in (result.explanation or "")


@pytest.mark.anyio
async def test_perplexity_scorer_empty_prompt_logprobs() -> None:
    """Scorer returns NaN when prompt logprobs list is None."""
    state = _task_state_with_prompt_logprobs(None)
    scorer = perplexity()
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert math.isnan(result.as_float())


@pytest.mark.anyio
async def test_perplexity_scorer_single_token() -> None:
    """Scorer works with a single prompt token."""
    prompt_lps = [Logprob(token="hi", logprob=-2.0)]
    state = _task_state_with_prompt_logprobs(prompt_lps)
    scorer = perplexity()
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert result.as_float() == pytest.approx(2.0)
    assert result.metadata is not None
    assert result.metadata["perplexity"] == pytest.approx(math.exp(2.0))


@pytest.mark.anyio
async def test_perplexity_scorer_no_choices() -> None:
    """Scorer returns NaN when model output has no choices."""
    state = simple_task_state(model_output="")
    state.output.choices = []
    scorer = perplexity()
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert math.isnan(result.as_float())


@pytest.mark.anyio
async def test_perplexity_scorer_unscorable_states_carry_reason() -> None:
    """Unscorable states return Score.unscored with a machine-readable reason."""
    scorer = perplexity()

    state = simple_task_state(model_output="")
    state.output.choices = []
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert result.reason == "scoring_failed"

    state = _task_state_with_prompt_logprobs(None)
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert result.reason == "scoring_failed"

    state = _task_state_with_prompt_logprobs([])
    result = await scorer(state, Target(["unused"]))
    assert result is not None
    assert result.reason == "scoring_failed"


# -- Metric helpers --


def _make_sample_score(num_tokens: int, sum_log_probs: float) -> SampleScore:
    """Build a SampleScore with perplexity metadata.

    NLL is derived from sum_log_probs and num_tokens to avoid
    inconsistent test data.
    """
    nll = -sum_log_probs / num_tokens if num_tokens > 0 else 0.0
    return SampleScore(
        score=Score(
            value=nll,
            metadata={
                "num_tokens": num_tokens,
                "sum_log_probs": sum_log_probs,
            },
        ),
    )


# -- perplexity_per_token tests --


def test_per_token_single_sample() -> None:
    scores = [_make_sample_score(num_tokens=5, sum_log_probs=-10.0)]
    result = perplexity_per_token()(scores)  # type: ignore[arg-type]
    assert result == pytest.approx(math.exp(2.0))


def test_per_token_multiple_samples_weighted() -> None:
    """Longer sample dominates the per-token metric."""
    scores = [
        _make_sample_score(num_tokens=10, sum_log_probs=-10.0),
        _make_sample_score(num_tokens=2, sum_log_probs=-6.0),
    ]
    result = perplexity_per_token()(scores)  # type: ignore[arg-type]
    # corpus NLL = -(-10 + -6) / (10 + 2) = 16/12
    assert result == pytest.approx(math.exp(16.0 / 12.0))


def test_per_token_empty() -> None:
    result = perplexity_per_token()([])
    assert math.isnan(float(result))  # type: ignore[arg-type]


def test_per_token_zero_tokens() -> None:
    scores = [_make_sample_score(num_tokens=0, sum_log_probs=0.0)]
    result = perplexity_per_token()(scores)  # type: ignore[arg-type]
    assert math.isnan(float(result))  # type: ignore[arg-type]


# -- perplexity_per_seq tests --


def test_per_seq_single_sample() -> None:
    """Single sample: per_token and per_seq should be identical."""
    scores = [_make_sample_score(num_tokens=5, sum_log_probs=-10.0)]
    per_tok = perplexity_per_token()(scores)  # type: ignore[arg-type]
    per_seq = perplexity_per_seq()(scores)  # type: ignore[arg-type]
    assert per_tok == pytest.approx(per_seq)


def test_per_seq_multiple_samples_equal_weight() -> None:
    """Per-seq gives equal weight to each sample regardless of length."""
    scores = [
        # 10 tokens, NLL per token = 1.0
        _make_sample_score(num_tokens=10, sum_log_probs=-10.0),
        # 2 tokens, NLL per token = 3.0
        _make_sample_score(num_tokens=2, sum_log_probs=-6.0),
    ]
    result = perplexity_per_seq()(scores)  # type: ignore[arg-type]
    # mean NLL per seq = (1.0 + 3.0) / 2 = 2.0
    assert result == pytest.approx(math.exp(2.0))


def test_per_seq_differs_from_per_token() -> None:
    """With variable-length samples, per_seq != per_token."""
    scores = [
        _make_sample_score(num_tokens=10, sum_log_probs=-10.0),
        _make_sample_score(num_tokens=2, sum_log_probs=-6.0),
    ]
    per_tok = perplexity_per_token()(scores)  # type: ignore[arg-type]
    per_seq = perplexity_per_seq()(scores)  # type: ignore[arg-type]
    # per_token = exp(16/12) ≈ 3.79, per_seq = exp(2.0) ≈ 7.39
    assert per_tok != pytest.approx(per_seq)
    assert per_tok < per_seq  # type: ignore[operator]  # longer sample (lower NLL) pulls per_token down


def test_per_seq_empty() -> None:
    result = perplexity_per_seq()([])
    assert math.isnan(float(result))  # type: ignore[arg-type]


def test_per_seq_zero_tokens_skipped() -> None:
    """Samples with zero tokens are skipped in per_seq."""
    scores = [
        _make_sample_score(num_tokens=0, sum_log_probs=0.0),
        _make_sample_score(num_tokens=5, sum_log_probs=-10.0),
    ]
    result = perplexity_per_seq()(scores)  # type: ignore[arg-type]
    assert result == pytest.approx(math.exp(2.0))


def test_per_token_overflow_returns_inf() -> None:
    """Very large negative log-likelihood returns inf without OverflowError."""
    scores = [_make_sample_score(num_tokens=10, sum_log_probs=-10000.0)]
    result = perplexity_per_token()(scores)  # type: ignore[arg-type]
    assert float(result) == math.inf  # type: ignore[arg-type]


def test_per_seq_overflow_returns_inf() -> None:
    """Very large negative log-likelihood returns inf without OverflowError."""
    scores = [_make_sample_score(num_tokens=10, sum_log_probs=-10000.0)]
    result = perplexity_per_seq()(scores)  # type: ignore[arg-type]
    assert float(result) == math.inf  # type: ignore[arg-type]


def _call_perplexity_metric(metric_fn: Metric, scores: list[SampleScore]) -> float:
    return cast(float, cast(MetricProtocol, metric_fn)(scores))


def test_perplexity_metrics_declare_unreduced() -> None:
    assert metric_scores(perplexity_per_token()) == "unreduced"
    assert metric_scores(perplexity_per_seq()) == "unreduced"
    assert metric_scores(metric_create("perplexity_per_token")) == "unreduced"
    assert metric_scores(metric_create("perplexity_per_seq")) == "unreduced"


def test_perplexity_metrics_skip_unscored_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scores = [
        SampleScore(sample_id="s1", score=Score.unscored(reason="scoring_failed")),
        SampleScore(
            sample_id="s2",
            score=Score.unscored(
                reason="excluded",
                metadata={"num_tokens": 100, "sum_log_probs": -500.0},
            ),
        ),
        _make_sample_score(num_tokens=4, sum_log_probs=-8.0),
    ]
    with caplog.at_level(logging.WARNING):
        per_tok = _call_perplexity_metric(perplexity_per_token(), scores)
        per_seq = _call_perplexity_metric(perplexity_per_seq(), scores)

    assert per_tok == pytest.approx(math.exp(2.0))
    assert per_seq == pytest.approx(math.exp(2.0))
    assert caplog.records == []


def test_per_token_skips_zero_token_metadata_with_nonzero_logprob() -> None:
    scores = [
        SampleScore(
            sample_id="s1",
            score=Score(value=0.0, metadata={"num_tokens": 0, "sum_log_probs": -5.0}),
        ),
        _make_sample_score(num_tokens=2, sum_log_probs=-4.0),
    ]
    assert _call_perplexity_metric(perplexity_per_token(), scores) == pytest.approx(
        math.exp(2.0)
    )


@solver
def _inject_prompt_logprobs(
    by_sample_epoch: dict[tuple[str | int, int], list[Logprob] | None],
) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state = await generate(state)
        lps = by_sample_epoch[(state.sample_id, state.epoch)]
        state.output.choices[0].prompt_logprobs = (
            Logprobs(content=lps) if lps is not None else None
        )
        return state

    return solve


@scorer(metrics=[perplexity_per_token(), perplexity_per_seq()])
def _epoch_perplexity_scorer(
    scores_by_key: dict[tuple[str | int, int], Score | None],
) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score | None:
        return scores_by_key[(state.sample_id, state.epoch)]

    return score


@pytest.mark.parametrize(
    ("nlls", "epochs"),
    [
        ((1.0, 3.0), 2),
        ((3.0, 1.0), 2),
        ((1.0, 3.0), Epochs(2, "mean")),
        ((3.0, 1.0), Epochs(2, "max")),
        ((1.0, 3.0), Epochs(2, ["mean", "max"])),
        ((1.0, 3.0), Epochs(2, [])),
        ((3.0, 1.0), Epochs(2, [])),
    ],
    ids=[
        "default-asc",
        "default-desc",
        "mean",
        "max-desc",
        "multi-reducer",
        "no-reducer-asc",
        "no-reducer-desc",
    ],
)
def test_perplexity_metrics_multi_epoch_order_independent(
    tmp_path: Path,
    nlls: tuple[float, float],
    epochs: int | Epochs,
) -> None:
    scores_by_key: dict[tuple[str | int, int], Score | None] = {
        ("s1", 1): Score(
            value=nlls[0], metadata={"num_tokens": 1, "sum_log_probs": -nlls[0]}
        ),
        ("s1", 2): Score(
            value=nlls[1], metadata={"num_tokens": 1, "sum_log_probs": -nlls[1]}
        ),
    }
    task = Task(
        dataset=[Sample(id="s1", input="x")],
        solver=[],
        scorer=_epoch_perplexity_scorer(scores_by_key),
        epochs=epochs,
    )
    log = eval(
        task,
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path),
    )[0]

    assert log.status == "success", log.error
    assert log.results is not None
    assert len(log.results.scores) == 1
    row = log.results.scores[0]
    assert row.reducer is None
    assert row.scored_samples == 2
    assert row.unscored_samples == 0
    assert row.metrics["perplexity_per_token"].value == pytest.approx(math.exp(2.0))
    assert row.metrics["perplexity_per_seq"].value == pytest.approx(math.exp(2.0))
    assert not log.reductions


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("use_target", [False, True], ids=["perplexity", "target"])
def test_builtin_perplexity_scorers_multi_epoch_unequal_tokens(
    tmp_path: Path,
    reverse_order: bool,
    use_target: bool,
) -> None:
    three_token_lps = [
        Logprob(token="ba", logprob=-1.0),
        Logprob(token="na", logprob=-1.0),
        Logprob(token="na", logprob=-1.0),
    ]
    one_token_lps = [Logprob(token="banana", logprob=-5.0)]
    if use_target:
        three_token_lps = [Logprob(token="ctx ", logprob=-99.0), *three_token_lps]
        one_token_lps = [Logprob(token="ctx ", logprob=-99.0), *one_token_lps]
    pair = (
        (one_token_lps, three_token_lps)
        if reverse_order
        else (three_token_lps, one_token_lps)
    )
    sample = Sample(
        id="s1",
        input="x",
        metadata={"target_text": "banana"} if use_target else None,
    )
    by_sample_epoch: dict[tuple[str | int, int], list[Logprob] | None] = {
        ("s1", 1): pair[0],
        ("s1", 2): pair[1],
    }

    task = Task(
        dataset=[sample],
        solver=[_inject_prompt_logprobs(by_sample_epoch)],
        scorer=target_perplexity() if use_target else perplexity(),
        epochs=2,
    )
    log = eval(
        task,
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path),
    )[0]

    assert log.status == "success", log.error
    assert log.results is not None
    assert len(log.results.scores) == 1
    row = log.results.scores[0]
    assert row.reducer is None
    assert row.scored_samples == 2
    assert row.metrics["perplexity_per_token"].value == pytest.approx(
        math.exp((3.0 + 5.0) / 4.0)
    )
    assert row.metrics["perplexity_per_seq"].value == pytest.approx(
        math.exp((1.0 + 5.0) / 2.0)
    )


@pytest.mark.parametrize("unscored_first", [True, False])
def test_perplexity_metrics_unscored_and_missing_epochs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    unscored_first: bool,
) -> None:
    valid = Score(value=3.0, metadata={"num_tokens": 2, "sum_log_probs": -6.0})
    unscored = Score.unscored(reason="scoring_failed")
    scores_by_key: dict[tuple[str | int, int], Score | None] = {
        ("s1", 1): unscored if unscored_first else valid,
        ("s1", 2): valid if unscored_first else unscored,
        ("s2", 1): None,
        ("s2", 2): Score(value=1.0, metadata={"num_tokens": 6, "sum_log_probs": -6.0}),
    }
    task = Task(
        dataset=[Sample(id="s1", input="x"), Sample(id="s2", input="y")],
        solver=[],
        scorer=_epoch_perplexity_scorer(scores_by_key),
        epochs=2,
    )
    with caplog.at_level(logging.WARNING):
        log = eval(
            task,
            model="mockllm/model",
            display="none",
            ctl_server=False,
            log_dir=str(tmp_path),
        )[0]

    assert log.status == "success", log.error
    assert log.results is not None
    row = log.results.scores[0]
    assert row.scored_samples == 2
    assert row.unscored_samples == 1
    assert row.metrics["perplexity_per_token"].value == pytest.approx(
        math.exp(12.0 / 8.0)
    )
    assert row.metrics["perplexity_per_seq"].value == pytest.approx(math.exp(2.0))
    assert not any("missing metadata keys" in r.getMessage() for r in caplog.records)


def test_perplexity_metrics_unequal_scored_epoch_counts_match_no_reducer(
    tmp_path: Path,
) -> None:
    scores_by_key: dict[tuple[str | int, int], Score | None] = {
        ("s1", 1): Score(value=1.0, metadata={"num_tokens": 2, "sum_log_probs": -2.0}),
        ("s1", 2): Score(value=1.0, metadata={"num_tokens": 2, "sum_log_probs": -2.0}),
        ("s2", 1): Score(value=4.0, metadata={"num_tokens": 4, "sum_log_probs": -16.0}),
        ("s2", 2): Score.unscored(reason="scoring_failed"),
    }
    dataset = [Sample(id="s1", input="x"), Sample(id="s2", input="y")]
    default_log = eval(
        Task(
            dataset=dataset,
            solver=[],
            scorer=_epoch_perplexity_scorer(scores_by_key),
            epochs=2,
        ),
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path / "default"),
    )[0]
    unreduced_log = eval(
        Task(
            dataset=dataset,
            solver=[],
            scorer=_epoch_perplexity_scorer(scores_by_key),
            epochs=Epochs(2, []),
        ),
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path / "unreduced"),
    )[0]

    assert default_log.results is not None and unreduced_log.results is not None
    d_row = default_log.results.scores[0]
    u_row = unreduced_log.results.scores[0]
    assert d_row.scored_samples == u_row.scored_samples == 3
    assert d_row.unscored_samples == u_row.unscored_samples == 1
    assert d_row.metrics["perplexity_per_token"].value == pytest.approx(
        math.exp(20.0 / 8.0)
    )
    assert d_row.metrics["perplexity_per_seq"].value == pytest.approx(
        math.exp((1.0 + 1.0 + 4.0) / 3.0)
    )
    assert d_row.metrics["perplexity_per_token"].value == pytest.approx(
        u_row.metrics["perplexity_per_token"].value
    )
    assert d_row.metrics["perplexity_per_seq"].value == pytest.approx(
        u_row.metrics["perplexity_per_seq"].value
    )


def test_perplexity_recompute_round_trip_and_excluded_epoch(tmp_path: Path) -> None:
    by_sample_epoch: dict[tuple[str | int, int], list[Logprob] | None] = {
        ("s1", 1): [Logprob(token="a", logprob=-1.0)],
        ("s1", 2): [
            Logprob(token="b", logprob=-3.0),
            Logprob(token="c", logprob=-3.0),
        ],
    }
    task = Task(
        dataset=[Sample(id="s1", input="x")],
        solver=[_inject_prompt_logprobs(by_sample_epoch)],
        scorer=perplexity(),
        epochs=2,
    )
    log = eval(
        task,
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path),
    )[0]

    path = str(tmp_path / "perplexity-roundtrip.eval")
    write_eval_log(log, path)
    reloaded = read_eval_log(path)
    assert reloaded.results is not None
    reloaded.results.scores[0].metrics["perplexity_per_token"].value = math.exp(1.0)
    reloaded.results.scores[0].metrics["perplexity_per_seq"].value = math.exp(1.0)

    recompute_metrics(reloaded)
    assert reloaded.results is not None
    row = reloaded.results.scores[0]
    assert row.reducer is None
    assert row.scored_samples == 2
    assert row.metrics["perplexity_per_token"].value == pytest.approx(
        math.exp(7.0 / 3.0)
    )
    assert row.metrics["perplexity_per_seq"].value == pytest.approx(math.exp(2.0))

    edit_score(
        reloaded,
        sample_id="s1",
        score_name="perplexity",
        edit=ScoreEdit(value=float("nan"), reason="excluded"),
        epoch=1,
    )
    assert reloaded.results is not None
    edited_row = reloaded.results.scores[0]
    assert edited_row.scored_samples == 1
    assert edited_row.unscored_samples == 1
    assert edited_row.metrics["perplexity_per_token"].value == pytest.approx(
        math.exp(3.0)
    )
    assert edited_row.metrics["perplexity_per_seq"].value == pytest.approx(
        math.exp(3.0)
    )


def test_perplexity_mixed_with_reduced_metric_and_recompute(tmp_path: Path) -> None:
    by_sample_epoch: dict[tuple[str | int, int], list[Logprob] | None] = {
        ("s1", 1): [Logprob(token="a", logprob=-1.0)],
        ("s1", 2): [Logprob(token="b", logprob=-3.0)],
    }
    task = Task(
        dataset=[Sample(id="s1", input="x")],
        solver=[_inject_prompt_logprobs(by_sample_epoch)],
        scorer=perplexity(),
        metrics=[perplexity_per_token(), mean()],
        epochs=Epochs(2, ["mean", "max"]),
        headline_metric=HeadlineMetric(metric="perplexity_per_token"),
    )
    log = eval(
        task,
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path),
    )[0]

    assert log.results is not None
    by_reducer = {score.reducer: score for score in log.results.scores}
    assert set(by_reducer) == {"mean", "max", None}
    assert by_reducer["mean"].metrics["mean"].value == pytest.approx(2.0)
    assert by_reducer["mean"].scored_samples == 1
    assert by_reducer["max"].metrics["mean"].value == pytest.approx(3.0)
    assert by_reducer["max"].scored_samples == 1
    assert by_reducer[None].metrics["perplexity_per_token"].value == pytest.approx(
        math.exp(2.0)
    )
    assert by_reducer[None].scored_samples == 2
    assert log.results.headline is not None
    assert log.results.headline.metric == "perplexity_per_token"
    assert log.results.headline.reducer is None

    path = str(tmp_path / "perplexity-mixed.eval")
    write_eval_log(log, path)
    reloaded = read_eval_log(path)
    recompute_metrics(reloaded)
    assert reloaded.results is not None
    assert [
        (
            s.name,
            s.reducer,
            s.scored_samples,
            {k: v.value for k, v in s.metrics.items()},
        )
        for s in reloaded.results.scores
    ] == [
        (
            s.name,
            s.reducer,
            s.scored_samples,
            {k: v.value for k, v in s.metrics.items()},
        )
        for s in log.results.scores
    ]
    assert reloaded.results.headline == log.results.headline


def test_perplexity_mixed_single_epoch_splits_views_and_default_headline(
    tmp_path: Path,
) -> None:
    by_sample_epoch: dict[tuple[str | int, int], list[Logprob] | None] = {
        ("s1", 1): [Logprob(token="a", logprob=-2.0)],
    }
    task = Task(
        dataset=[Sample(id="s1", input="x")],
        solver=[_inject_prompt_logprobs(by_sample_epoch)],
        scorer=perplexity(),
        metrics=[perplexity_per_token(), mean()],
    )
    log = eval(
        task,
        model="mockllm/model",
        display="none",
        ctl_server=False,
        log_dir=str(tmp_path),
    )[0]

    assert log.results is not None
    assert [(s.reducer, list(s.metrics)) for s in log.results.scores] == [
        ("mean", ["mean"]),
        (None, ["perplexity_per_token"]),
    ]
    assert log.results.scores[0].metrics["mean"].value == pytest.approx(2.0)
    assert log.results.scores[1].metrics["perplexity_per_token"].value == pytest.approx(
        math.exp(2.0)
    )
    assert log.results.headline is not None
    assert log.results.headline.metric == "mean"
    assert log.results.headline.reducer == "mean"
