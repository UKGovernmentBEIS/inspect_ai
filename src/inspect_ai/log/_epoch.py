from typing import Literal, NamedTuple

from inspect_ai._util.registry import (
    is_registry_object,
    registry_info,
    registry_log_name,
)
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
    rows = [row for row in log.results.scores if row.scorer == score.scorer]
    if any(
        row is not score
        and (
            row.params != score.params
            or (row.name == score.name and row.reducer is None)
        )
        for row in rows
    ):
        return unknown

    if scorers and (selected is None or selected.score_name is None):
        used = {row.scorer for row in log.results.scores}
        if len(rows) > 1 or (selected is not None and not used.issuperset(names)):
            matches = [s for s in scorers if _could_match(s, score)]
            if matches and all(s.metrics == matches[0].metrics for s in matches):
                selected = matches[0]
            elif len(rows) > 1:
                return unknown
            else:
                selected = None
    if (
        selected
        and selected.options
        and score.params
        and selected.options != score.params
    ):
        return unknown

    named = {row.reducer for row in rows if row.reducer is not None}
    if named:
        return raw if named == set(reducers or ["mean"]) else unknown

    from ._recorders.eval import LazyList

    mode = _builtin_unreduced(selected, score) if selected is not None else None
    mean_config = reducers is None or reducers == ["mean"]
    if log.reductions is not None and not isinstance(log.reductions, LazyList):
        records = [r.reducer for r in log.reductions if r.scorer == score.scorer]
        if records:
            return (
                mean
                if records == [None] and mean_config and mode is not True
                else unknown
            )
        if not log.reductions and len(rows) == len(log.results.scores):
            return raw if mode is not False else unknown

    if mode is True:
        return raw
    return mean if mode is False and mean_config else unknown


def _could_match(scorer: EvalScorer, score: EvalScore) -> bool:
    """Match possible generated names when unexecuted scorers shift the suffixes."""
    if scorer.score_name is not None or not score.scorer.startswith(scorer.name):
        return False
    suffix = score.scorer[len(scorer.name) :]
    if suffix and not suffix.isdecimal():
        return False
    return all(
        key not in score.params or score.params[key] == value
        for key, value in (scorer.options or {}).items()
    )


def _builtin_unreduced(selected: EvalScorer, score: EvalScore) -> bool | None:
    from inspect_ai._eval.score import _flatten_metric_definitions
    from inspect_ai.scorer import _metrics
    from inspect_ai.scorer._metrics.categorical import _frequency

    definitions = _flatten_metric_definitions(selected.metrics or [])
    declared = {registry_log_name(d.name) for d in definitions}
    if not score.metrics or any(
        (m.group or m.name) not in declared for m in score.metrics.values()
    ):
        return None

    builtin = {}
    for factory in [*vars(_metrics).values(), _frequency]:
        if factory is _metrics.aggregate or factory is _metrics.grouped:
            continue
        if is_registry_object(factory, "metric"):
            info = registry_info(factory)
            builtin[info.name] = info.metadata.get(METRIC_SCORES) == "unreduced"
    modes = {builtin.get(d.name) for d in definitions}
    return modes.pop() if len(modes) == 1 else None
