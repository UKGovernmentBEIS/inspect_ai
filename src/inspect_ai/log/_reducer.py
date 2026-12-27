"""Effective epoch reducer resolution for evaluation logs."""

from typing import NamedTuple

from inspect_ai._util.registry import registry_info, registry_lookup

from ._config_update import effective_eval_config
from ._log import EvalLog, EvalScore


class EffectiveEpochReducer(NamedTuple):
    """Effective epoch reduction applied to an eval score."""

    reducer: str | None
    """Name of the epoch reducer applied (e.g. ``"mean"``), or ``None`` if no epoch reduction was applied."""

    epochs: int
    """Number of epochs in the evaluation (defaults to 1 when omitted from config)."""


def effective_epoch_reducer(log: EvalLog, score: EvalScore) -> EffectiveEpochReducer:
    """Resolve the effective epoch reducer and epoch count for an eval score.

    Preserves all stored fields on ``log`` and ``score``. Distinguishes implicit
    ``"mean"`` reduction (when ``epochs_reducer`` was omitted) from explicitly
    disabled reduction (``epochs_reducer=[]``) and unreduced metric views
    (``@metric(scores="unreduced")``).

    Args:
        log: Evaluation log (header-only logs are sufficient).
        score: Score entry from ``log.results.scores``.

    Returns:
        ``EffectiveEpochReducer`` with ``reducer`` (``str | None``) and ``epochs`` (``int``).
    """
    config = effective_eval_config(log)
    epochs = config.epochs if config.epochs is not None else 1

    if score.reducer is not None:
        return EffectiveEpochReducer(reducer=score.reducer, epochs=epochs)

    # Non-None epochs_reducer with score.reducer is None means either reduction
    # was explicitly disabled ([]) or this score is an unreduced metric view
    # alongside explicit reducers.
    if config.epochs_reducer is not None:
        return EffectiveEpochReducer(reducer=None, epochs=epochs)

    if (
        _has_reduced_sibling(log, score)
        or _all_metrics_unreduced(score)
        or _has_unreduced_sample_count(log, score, epochs)
    ):
        return EffectiveEpochReducer(reducer=None, epochs=epochs)

    return EffectiveEpochReducer(reducer="mean", epochs=epochs)


def _has_reduced_sibling(log: EvalLog, score: EvalScore) -> bool:
    if log.results is None:
        return False
    return any(
        other is not score
        and other.scorer == score.scorer
        and other.name == score.name
        and other.reducer is not None
        for other in log.results.scores
    )


def _all_metrics_unreduced(score: EvalScore) -> bool:
    if not score.metrics:
        return False
    from inspect_ai.scorer._metric import METRIC_SCORES

    for eval_metric in score.metrics.values():
        metric_name = eval_metric.group or eval_metric.name
        registered = registry_lookup("metric", metric_name)
        if registered is None:
            return False
        if registry_info(registered).metadata.get(METRIC_SCORES, "auto") != "unreduced":
            return False
    return True


def _has_unreduced_sample_count(log: EvalLog, score: EvalScore, epochs: int) -> bool:
    if (
        epochs <= 1
        or log.results is None
        or log.results.total_samples <= 0
        or score.scored_samples is None
        or score.unscored_samples is None
    ):
        return False
    return (
        score.scored_samples + score.unscored_samples
    ) * epochs > log.results.total_samples
