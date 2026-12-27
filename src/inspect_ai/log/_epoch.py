from typing import Literal, NamedTuple

from inspect_ai._util.registry import is_registry_object, registry_info
from inspect_ai.scorer._metric import METRIC_SCORES

from ._log import EvalLog, EvalScore, EvalScorer


class EffectiveEpochReducer(NamedTuple):
    """Reducer kind, configured epoch count and optional reducer name."""

    kind: Literal["reduced", "unreduced", "unknown"]
    epochs: int
    name: str | None = None


def effective_epoch_reducer(log: EvalLog, score: EvalScore) -> EffectiveEpochReducer:
    """Resolve the epoch reduction for one result.

    Args:
        log: Evaluation log or header.
        score: An entry in `log.results.scores`.

    Returns:
        The reduction kind, configured epoch count and reducer name, if known.
    """
    config = log.eval.config
    epochs = config.epochs or 1
    unknown = EffectiveEpochReducer("unknown", epochs)
    raw = EffectiveEpochReducer("unreduced", epochs)
    mean = EffectiveEpochReducer("reduced", epochs, "mean")
    if not log.results or not any(row is score for row in log.results.scores):
        return unknown

    reducers = config.epochs_reducer
    if score.reducer is not None:
        if not score.reducer or (
            reducers is not None and score.reducer not in reducers
        ):
            return unknown
        return EffectiveEpochReducer("reduced", epochs, score.reducer)

    if reducers == []:
        return raw

    from inspect_ai._eval.score import _header_score_names

    scorers = log.eval.scorers or []
    try:
        names = _header_score_names(scorers)
    except ValueError:
        return unknown
    selected = scorers[names.index(score.scorer)] if score.scorer in names else None
    if selected is not None and selected.score_name is None:
        used = {row.scorer for row in log.results.scores}
        if any(
            name not in used
            and other.score_name is None
            and other.name == selected.name
            and other.metrics != selected.metrics
            for name, other in zip(names, scorers, strict=True)
        ):
            return unknown

    rows = [row for row in log.results.scores if row.scorer == score.scorer]
    if any(
        row is not score and row.name == score.name and row.reducer is None
        for row in rows
    ):
        return unknown

    named = {row.reducer for row in rows if row.reducer is not None}
    if named:
        return raw if named == set(reducers or ["mean"]) else unknown

    from ._recorders.eval import LazyList

    mean_config = reducers is None or reducers == ["mean"]
    if log.reductions is not None and not isinstance(log.reductions, LazyList):
        records = [r.reducer for r in log.reductions if r.scorer == score.scorer]
        if records:
            return mean if records == [None] and mean_config else unknown
        if not log.reductions and len(rows) == len(log.results.scores):
            return raw

    mode = _builtin_unreduced(selected) if selected is not None else None
    if mode is True:
        return raw
    return mean if mode is False and mean_config else unknown


def _builtin_unreduced(selected: EvalScorer) -> bool | None:
    from inspect_ai._eval.score import _flatten_metric_definitions
    from inspect_ai.scorer import _metrics
    from inspect_ai.scorer._metrics.categorical import _frequency

    builtin = {}
    for factory in [*vars(_metrics).values(), _frequency]:
        if is_registry_object(factory, "metric"):
            info = registry_info(factory)
            builtin[info.name] = info.metadata.get(METRIC_SCORES) == "unreduced"
    modes = {
        builtin.get(definition.name)
        for definition in _flatten_metric_definitions(selected.metrics or [])
    }
    return modes.pop() if len(modes) == 1 else None
