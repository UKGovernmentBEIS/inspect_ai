from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import TYPE_CHECKING, cast

from inspect_ai._util._async import is_callable_coroutine
from inspect_ai._util.registry import (
    RegistryInfo,
    has_registry_params,
    is_registry_object,
    registry_info,
    registry_lookup,
    registry_params,
    set_registry_info,
    set_registry_params,
)
from inspect_ai.solver._task_state import TaskState

from ._metric import Metric, Score
from ._scorer import SCORER_METRICS, Scorer, scorer_metrics, unique_scorer_name
from ._target import Target

if TYPE_CHECKING:
    from inspect_scout import Scanner, Transcript

SCORER_SCORE_NAME = "__SCORER_SCORE_NAME__"
SCORER_METRICS_OVERRIDE = "__SCORER_METRICS_OVERRIDE__"

NormalizedScorerMetrics = (
    list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]]
)


def scorer_score_name(scorer: Scorer) -> str | None:
    """Return the score name override set by `scorer_with()`, if any."""
    name = getattr(scorer, SCORER_SCORE_NAME, None)
    return name if isinstance(name, str) else None


def scorer_metrics_override(scorer: Scorer) -> NormalizedScorerMetrics | None:
    """Return the metrics override attached by `scorer_with()`, if any."""
    override = getattr(scorer, SCORER_METRICS_OVERRIDE, None)
    if override is not None:
        return cast(NormalizedScorerMetrics, override)
    return None


def strip_scorer_score_name(scorer: Scorer) -> Scorer:
    """Return a scorer without any `scorer_with()` score name override."""
    if scorer_score_name(scorer) is None:
        return scorer
    wrapped = scorer_with(scorer)
    delattr(wrapped, SCORER_SCORE_NAME)
    return wrapped


def _validate_metric(item: object) -> Metric:
    if is_registry_object(item) and not is_registry_object(item, type="metric"):
        info = registry_info(item)
        raise TypeError(
            f"scorer_with() expected a Metric instance, got registered {info.type} '{info.name}'."
        )
    if is_registry_object(item, type="metric") and not has_registry_params(item):
        info = registry_info(item)
        raise TypeError(
            f"scorer_with() expected a Metric instance, got uncalled metric factory '{info.name}'."
        )
    if inspect.isclass(item) or not isinstance(item, Metric):
        raise TypeError(
            f"scorer_with() expected a Metric instance (got {type(item).__name__})."
        )
    return item


def _normalize_metric_list(
    metrics: Sequence[Metric],
) -> list[Metric]:
    if isinstance(metrics, (str, bytes)) or not isinstance(metrics, Sequence):
        raise TypeError(
            f"scorer_with() metric group must be a sequence of metrics (got {type(metrics).__name__})."
        )
    return [_validate_metric(item) for item in metrics]


def _normalize_metric_mapping(
    metrics: Mapping[str, Sequence[Metric]],
) -> dict[str, list[Metric]]:
    result: dict[str, list[Metric]] = {}
    for key, metric_list in metrics.items():
        if not isinstance(key, str):
            raise TypeError(
                f"scorer_with() metric group key must be a str (got {type(key).__name__})."
            )
        result[key] = _normalize_metric_list(metric_list)
    return result


def _normalize_metrics(
    metrics: Sequence[Metric | Mapping[str, Sequence[Metric]]]
    | Mapping[str, Sequence[Metric]],
) -> NormalizedScorerMetrics:
    if isinstance(metrics, Mapping):
        return _normalize_metric_mapping(metrics)
    if isinstance(metrics, (str, bytes)) or not isinstance(metrics, Sequence):
        raise TypeError(
            f"scorer_with() metrics must be a sequence or mapping of metrics (got {type(metrics).__name__})."
        )
    normalized: list[Metric | dict[str, list[Metric]]] = []
    for item in metrics:
        if isinstance(item, Mapping):
            normalized.append(_normalize_metric_mapping(item))
        else:
            normalized.append(_validate_metric(item))
    return normalized


def resolve_scorer_score_names(
    scorers: Sequence[Scorer] | None,
    *,
    existing: set[str] | None = None,
) -> list[str] | None:
    """Resolve score names when one or more scorers carry a `scorer_with()` name.

    Returns `None` when no scorer carries an explicit name so default generated
    naming remains unchanged. Explicit names must be unique and must not clash
    with `existing` (for example, scores already present when appending to a
    log); unnamed scorers in the same sequence receive generated names that
    avoid both `existing` and all explicit names.
    """
    if not scorers:
        return None

    explicit = [scorer_score_name(scorer) for scorer in scorers]
    if all(name is None for name in explicit):
        return None

    chosen = [name for name in explicit if name is not None]
    duplicates = sorted({name for name in chosen if chosen.count(name) > 1})
    if duplicates:
        raise ValueError(f"Duplicate score names: {', '.join(duplicates)}.")

    taken = existing if existing is not None else set()
    clashes = [name for name in chosen if name in taken]
    if clashes:
        raise ValueError(
            f"Score names already in the log: {', '.join(clashes)}. "
            "Choose other names or use action='overwrite'."
        )

    reserved = [*taken, *chosen]
    score_names: list[str] = []
    for scorer, name in zip(scorers, explicit, strict=True):
        score_names.append(
            name
            if name is not None
            else unique_scorer_name(scorer, [*reserved, *score_names])
        )
    return score_names


def scorer_with(
    scorer: Scorer | Scanner[Transcript],
    name: str | None = None,
    metrics: Sequence[Metric | Mapping[str, Sequence[Metric]]]
    | Mapping[str, Sequence[Metric]]
    | None = None,
) -> Scorer:
    """Scorer with modified score name and/or metrics.

    Returns a new scorer wrapping `scorer` without mutating the original
    instance, so a single scorer can safely be adapted into multiple named
    variations across one or more tasks.

    Can be applied either to an instantiated scorer (for example,
    `scorer_with(model_graded_qa(model="openai/gpt-4"), "model_graded_qa:gpt-4")`)
    or to the inner async scoring function returned from a `@scorer` factory
    to compute a scorer's name or metrics dynamically from its arguments.

    Args:
        scorer: Scorer instance (or inner async scoring callable inside a
            `@scorer` factory, or a `Scanner`) to adapt.
        name: Optional score name override. Must be a non-empty string.
        metrics: Optional metrics override for this scorer.

    Returns:
        A new scorer with the requested modifications.
    """
    if is_registry_object(scorer, type="scanner"):
        from inspect_scout import as_scorer

        resolved_scorer: Scorer = as_scorer(cast("Scanner[Transcript]", scorer))
    else:
        if is_registry_object(scorer) and not is_registry_object(scorer, type="scorer"):
            info = registry_info(scorer)
            raise TypeError(
                f"Expected a Scorer, got registered {info.type} '{info.name}'."
            )
        if inspect.isclass(scorer):
            raise TypeError(
                "scorer_with() requires an instantiated Scorer, not a class."
            )
        if (
            is_registry_object(scorer, type="scorer")
            and not has_registry_params(scorer)
            and (
                inspect.isclass(getattr(scorer, "__wrapped__", None))
                or not is_callable_coroutine(scorer)
                or registry_lookup("scorer", registry_info(scorer).name) is scorer
            )
        ):
            raise TypeError(
                "scorer_with() requires an instantiated Scorer, not a scorer factory."
            )
        if not is_callable_coroutine(scorer):
            raise TypeError("scorer_with() requires an async Scorer callable.")
        resolved_scorer = cast(Scorer, scorer)

    if name is not None and (not isinstance(name, str) or not name):
        raise ValueError(f"Score name must be a non-empty string: {name!r}.")

    normalized_metrics = _normalize_metrics(metrics) if metrics is not None else None

    async def wrapped(state: TaskState, target: Target) -> Score | None:
        return await resolved_scorer(state, target)

    for attr in ("__name__", "__qualname__", "__doc__", "__module__"):
        if hasattr(resolved_scorer, attr):
            setattr(wrapped, attr, getattr(resolved_scorer, attr))

    effective_name = name if name is not None else scorer_score_name(resolved_scorer)
    if effective_name is not None:
        setattr(wrapped, SCORER_SCORE_NAME, effective_name)

    pending_metrics = (
        normalized_metrics
        if normalized_metrics is not None
        else (
            scorer_metrics(resolved_scorer)
            if is_registry_object(resolved_scorer, type="scorer")
            and scorer_metrics_override(resolved_scorer) is not None
            else scorer_metrics_override(resolved_scorer)
        )
    )
    if pending_metrics is not None:
        setattr(wrapped, SCORER_METRICS_OVERRIDE, pending_metrics)

    if is_registry_object(resolved_scorer, type="scorer"):
        existing_info = registry_info(resolved_scorer)
        new_metadata = dict(existing_info.metadata)
        if normalized_metrics is not None:
            new_metadata[SCORER_METRICS] = normalized_metrics
        set_registry_info(
            wrapped,
            RegistryInfo(
                type=existing_info.type,
                name=existing_info.name,
                metadata=new_metadata,
            ),
        )
        if has_registry_params(resolved_scorer):
            set_registry_params(wrapped, deepcopy(registry_params(resolved_scorer)))

    return wrapped
