import fnmatch
import inspect
import logging
import math
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Tuple, TypeGuard, cast, get_args, get_origin, get_type_hints

from inspect_ai._util.logger import warn_once
from inspect_ai._util.registry import (
    registry_info,
    registry_log_name,
    registry_params,
    registry_unqualified_name,
)
from inspect_ai.log import (
    EvalMetric,
    EvalResults,
    EvalSampleScore,
    EvalScore,
    HeadlineMetric,
)
from inspect_ai.log._headline import headline_metric_ref, resolve_headline_metric
from inspect_ai.log._log import EvalSampleReductions
from inspect_ai.scorer import Metric, Score, Scorer
from inspect_ai.scorer._metric import (
    MetricDeprecated,
    MetricProtocol,
    MetricScores,
    SampleScore,
    Value,
    metric_scores,
    score_is_excluded,
)
from inspect_ai.scorer._metrics.accuracy import accuracy
from inspect_ai.scorer._metrics.std import stderr
from inspect_ai.scorer._reducer import ScoreReducer, mean_score, reducer_log_name
from inspect_ai.scorer._scorer import (
    SCORER_METRICS,
    scorer_metrics,
    unique_scorer_name,
)
from inspect_ai.util._early_stopping import EarlyStoppingSummary

logger = logging.getLogger(__name__)


Metrics = list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]]


@dataclass
class ScorerInfo:
    name: str
    metrics: Metrics
    params: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def from_scorer(scorer: Scorer) -> "ScorerInfo":
        name = registry_unqualified_name(scorer)
        metrics = scorer_metrics(scorer)
        metadata = deepcopy(registry_info(scorer).metadata)
        del metadata[SCORER_METRICS]
        params = registry_params(scorer)
        return ScorerInfo(name=name, metrics=metrics, params=params, metadata=metadata)

    @staticmethod
    def from_name(name: str) -> "ScorerInfo":
        from inspect_ai._eval.loader import scorer_from_registry

        # load the scorer to gather that scorer's metrics. score keys can come
        # from a log, so they are registry names only (never file specs)
        try:
            scorer = scorer_from_registry(name)
        except Exception:
            scorer = None

        # use the metrics if we were able to load the scorer
        # otherwise, use the default metrics
        if scorer is not None:
            metrics = scorer_metrics(scorer)
        else:
            metrics = [accuracy(), stderr()]

        return ScorerInfo(name=name, metrics=metrics)


def eval_results(
    samples: int,
    scores: list[dict[str, SampleScore]],
    reducers: ScoreReducer | list[ScoreReducer] | None,
    scorers: list[Scorer] | list[ScorerInfo] | None,
    metrics: Metrics | None,
    scorer_names: list[str] | None = None,
    early_stopping: EarlyStoppingSummary | None = None,
    metadata: dict[str, Any] | None = None,
    completed_samples: int | None = None,
    headline_metric: HeadlineMetric | None = None,
    logged_samples: int | None = None,
) -> Tuple[EvalResults, list[EvalSampleReductions] | None]:
    # initialise results
    results = EvalResults(
        total_samples=samples,
        logged_samples=logged_samples,
        # `scores` also carries samples that errored but were still scored (by
        # score_on_error, or by scorers that ran before another one raised), so
        # its length is not the number of samples that completed without error.
        # Callers that know that count pass it in; the fallback to the number
        # of scored samples covers only callers that genuinely can't know it
        # (e.g. an eval run with --no-log-samples, where the per-sample error
        # state was never recorded).
        completed_samples=(
            completed_samples if completed_samples is not None else len(scores)
        ),
        early_stopping=early_stopping,
        metadata=metadata,
    )
    reductions = None

    # extract scorers info from scorers then create scorers info for any
    # scores not already accounted for by a scorer name
    scorers_info = [
        s if isinstance(s, ScorerInfo) else ScorerInfo.from_scorer(s)
        for s in (scorers or [])
    ]

    # use resolved scorer names to detect scores that are present in task state
    # that don't have a corresponding scorer
    resolved_scorer_names = (
        set(scorer_names)
        if scorer_names is not None
        else set(_unique_scorer_names(scorers_info))
    )

    for sample_scores in scores:
        for name, sample_score in sample_scores.items():
            if sample_score.scorer is None and name not in resolved_scorer_names:
                # the scorer info for this score
                scorer_info = ScorerInfo.from_name(name)

                # resolve the task scores
                if metrics is not None:
                    scorer_info.metrics = metrics

                # capture the scorer information
                scorers_info.append(scorer_info)
                resolved_scorer_names.add(name)

    # record scorer
    if len(scorers_info) > 0:
        result_scores: list[EvalScore] = []
        sample_reductions: list[EvalSampleReductions] = []
        for index, scorer_info in enumerate(scorers_info):
            # this scorer (if an explicit list of scorer name is provided, use those
            # otherwise, generate a unique name for the scorer)
            scorer_name = (
                scorer_names[index]
                if scorer_names and index < len(scorer_names)
                else unique_scorer_name(
                    scorer_info.name, [eval_score.name for eval_score in result_scores]
                )
            )

            # scores for this scorer
            resolved_scores = [
                score[scorer_name] for score in scores if scorer_name in score
            ]

            eval_scores, reductions = compute_eval_scores_for_views(
                resolved_scores,
                scorer_info.metrics,
                scorer_name,
                scorer_info,
                reducers,
            )
            result_scores.extend(eval_scores)
            sample_reductions.extend(reductions)

            # build results
        results.scores = result_scores
        reductions = sample_reductions

    resolved_headline = resolve_headline_metric(results, headline_metric)
    if resolved_headline is not None:
        results.headline = headline_metric_ref(resolved_headline)

    return results, reductions


def compute_eval_scores_for_views(
    scores: list[SampleScore],
    metrics: Metrics,
    scorer_name: str,
    scorer_info: ScorerInfo,
    reducers: ScoreReducer | list[ScoreReducer] | None,
) -> tuple[list[EvalScore], list[EvalSampleReductions]]:
    result_scores: list[EvalScore] = []
    sample_reductions: list[EvalSampleReductions] = []

    if isinstance(reducers, list) and len(reducers) == 0:
        if _has_explicit_reduced_metrics(metrics) and _has_repeated_sample_ids(scores):
            raise ValueError(
                f"Scorer '{scorer_info.name}' has metrics with "
                '@metric(scores="reduced") but epoch reduction is disabled. '
                'Configure an epochs reducer or use scores="auto"/"unreduced".'
            )
        result_scores.extend(
            compute_eval_scores(scores, metrics, scorer_name, scorer_info, None)
        )
        return result_scores, sample_reductions

    reduced_metrics = _filter_metrics_by_scores(metrics, {"auto", "reduced"})
    unreduced_metrics = _filter_metrics_by_scores(metrics, {"unreduced"})
    mixed_views = reduced_metrics is not None and unreduced_metrics is not None

    if reduced_metrics is not None:
        for reducer, reducer_display_nm in _reduced_views(reducers, mixed_views):
            reduced_scores = reduce_scores(scores, reducer=reducer)
            sample_reductions.append(
                EvalSampleReductions(
                    scorer=scorer_name,
                    reducer=reducer_display_nm,
                    samples=[
                        EvalSampleScore(**ss.score.__dict__, sample_id=ss.sample_id)
                        for ss in reduced_scores
                    ],
                )
            )
            result_scores.extend(
                compute_eval_scores(
                    reduced_scores,
                    reduced_metrics,
                    scorer_name,
                    scorer_info,
                    reducer_display_nm,
                )
            )

    if unreduced_metrics is not None:
        result_scores.extend(
            compute_eval_scores(
                scores, unreduced_metrics, scorer_name, scorer_info, None
            )
        )

    return result_scores, sample_reductions


def compute_eval_scores(
    scores: list[SampleScore],
    metrics: Metrics,
    scorer_name: str,
    scorer_info: ScorerInfo,
    reducer_display_nm: str | None = None,
) -> list[EvalScore]:
    result_scores: list[EvalScore] = []
    # Compute metrics for this scorer
    if isinstance(metrics, list):
        ## split the metrics into the simple metrics and any dictionary
        ## metrics, to be processed independently
        simple_metrics, dict_metrics = split_metrics(metrics)

        # If there is a simple list of metrics
        # just compute the metrics for this scorer
        result_scores.extend(
            scorer_for_metrics(
                scorer_name=scorer_name,
                scorer_info=scorer_info,
                sample_scores=scores,
                metrics=simple_metrics,
                reducer_name=reducer_display_nm,
            )
        )
        for dict_metric in dict_metrics:
            result_scores.extend(
                scorers_from_metric_dict(
                    scorer_name=scorer_name,
                    scorer_info=scorer_info,
                    sample_scores=scores,
                    metrics=dict_metric,
                    reducer_name=reducer_display_nm,
                )
            )
    else:
        # If there is a dictionary of metrics, apply
        # the metrics to the values within the scores
        # (corresponding by key) and emit an EvalScorer for
        # each key (which effectively creates multiple scorers
        # by expanding a dictionary score value into multiple
        # results with metrics)
        result_scores.extend(
            scorers_from_metric_dict(
                scorer_name=scorer_name,
                scorer_info=scorer_info,
                sample_scores=scores,
                metrics=metrics,
                reducer_name=reducer_display_nm,
            )
        )

    return result_scores


def _unique_scorer_names(scorers_info: list[ScorerInfo]) -> list[str]:
    """Mirror result score names so duplicate header scorers are accounted for."""
    scorer_names: list[str] = []
    for scorer_info in scorers_info:
        scorer_names.append(unique_scorer_name(scorer_info.name, scorer_names))
    return scorer_names


def _flatten_metrics(
    metrics: Metrics,
) -> Iterator[Metric]:
    if isinstance(metrics, dict):
        for ms in metrics.values():
            yield from ms
    else:
        for m in metrics:
            if isinstance(m, dict):
                for ms in m.values():
                    yield from ms
            else:
                yield m


def _filter_metrics_by_scores(
    metrics: Metrics, modes: set[MetricScores]
) -> Metrics | None:
    if isinstance(metrics, dict):
        dict_result: dict[str, list[Metric]] = {}
        for key, metric_list in metrics.items():
            filtered_metrics = [m for m in metric_list if metric_scores(m) in modes]
            if filtered_metrics:
                dict_result[key] = filtered_metrics
        return dict_result or None

    list_result: list[Metric | dict[str, list[Metric]]] = []
    for metric_item in metrics:
        if isinstance(metric_item, dict):
            filtered_dict: dict[str, list[Metric]] = {}
            for key, metric_list in metric_item.items():
                filtered_metrics = [m for m in metric_list if metric_scores(m) in modes]
                if filtered_metrics:
                    filtered_dict[key] = filtered_metrics
            if filtered_dict:
                list_result.append(filtered_dict)
        elif metric_scores(metric_item) in modes:
            list_result.append(metric_item)
    return list_result or None


def _has_explicit_reduced_metrics(metrics: Metrics) -> bool:
    return any(metric_scores(m) == "reduced" for m in _flatten_metrics(metrics))


def _has_repeated_sample_ids(scores: list[SampleScore]) -> bool:
    sample_ids: set[str] = set()
    for score in scores:
        if score.sample_id is None:
            continue
        sample_id = str(score.sample_id)
        if sample_id in sample_ids:
            return True
        sample_ids.add(sample_id)
    return False


def _reduced_views(
    reducers: ScoreReducer | list[ScoreReducer] | None,
    name_implicit_mean: bool,
) -> list[tuple[ScoreReducer, str | None]]:
    if reducers is None:
        return [(mean_score(), "mean" if name_implicit_mean else None)]
    reducers = reducers if isinstance(reducers, list) else [reducers]
    return [(reducer, reducer_log_name(reducer)) for reducer in reducers]


def split_metrics(
    metrics: list[Metric | dict[str, list[Metric]]],
) -> tuple[list[Metric], list[dict[str, list[Metric]]]]:
    metric_list: list[Metric] = []
    dict_list: list[dict[str, list[Metric]]] = []

    for metric in metrics:
        if isinstance(metric, Metric):
            metric_list.append(metric)
        elif isinstance(metric, dict):
            dict_list.append(metric)

    return metric_list, dict_list


def scorer_for_metrics(
    scorer_name: str,
    scorer_info: ScorerInfo,
    sample_scores: list[SampleScore],
    metrics: list[Metric],
    reducer_name: str | None = None,
) -> list[EvalScore]:
    results: list[EvalScore] = []

    ## filter the sample_scores to exclude Nan values, which will not be scored
    ## unscored_samples to note the number of samples that were not scored
    sample_scores_with_values = []
    for sample_score in sample_scores:
        if not isinstance(sample_score.score.value, float) or not math.isnan(
            sample_score.score.value
        ):
            sample_scores_with_values.append(sample_score)

    unscored_samples = len(sample_scores) - len(sample_scores_with_values)
    scored_samples = len(sample_scores_with_values)

    # we want to use simple names for metrics in the metrics dict
    # (i.e. without package prefixes). we do this by getting the
    # unqualified name, then appending a suffix if there are duplicates
    # this keeps the code straightforward and intuitive for users
    # programming against the log (e.g. metrics["accuracy"]) vs.
    # metrics["pkgname/accuracy"])
    list_metrics: dict[str, EvalMetric] = {}
    for metric in metrics:
        group = registry_unqualified_name(metric)
        key = metrics_unique_key(group, list(list_metrics.keys()))
        params = registry_params(metric)
        # process metric values
        if len(sample_scores_with_values) > 0:
            metric_value = call_metric(metric, sample_scores_with_values)
        else:
            metric_value = empty_metric_value(metric)
        base_metric_name = registry_log_name(metric)

        # If the metric value is a dictionary, turn each of the entries
        # in the dictionary into a result
        if isinstance(metric_value, Mapping):
            for metric_key, value in metric_value.items():
                if value is not None:
                    name = metrics_unique_key(metric_key, list(list_metrics.keys()))
                    list_metrics[name] = EvalMetric(
                        name=metric_key,
                        group=group,
                        value=float(value),
                        params=params,
                    )

        # If the metric value is a list, turn each element in the list
        # into a result
        elif isinstance(metric_value, Sequence) and not isinstance(
            metric_value, str | bytes
        ):
            for index, value in enumerate(metric_value):
                if value is not None:
                    count = str(index + 1)
                    name = metrics_unique_key(
                        with_suffix(key, count), list(list_metrics.keys())
                    )

                    list_metrics[name] = EvalMetric(
                        name=count, group=group, value=float(value), params=params
                    )

        # the metric is a float, str, or int
        else:
            list_metrics[key] = EvalMetric(
                name=base_metric_name, value=float(metric_value), params=params
            )

    # build results
    results.append(
        EvalScore(
            scorer=scorer_name,
            reducer=reducer_name,
            name=scorer_name,
            params=scorer_info.params,
            metadata=scorer_info.metadata
            if len(scorer_info.metadata.keys()) > 0
            else None,
            metrics=list_metrics,
            scored_samples=scored_samples,
            unscored_samples=unscored_samples,
        )
    )
    return results


def scorers_from_metric_dict(
    scorer_name: str,
    scorer_info: ScorerInfo,
    sample_scores: list[SampleScore],
    metrics: dict[str, list[Metric]],
    reducer_name: str | None = None,
) -> list[EvalScore]:
    results: list[EvalScore] = []

    # Expand any metric keys. Use the first sample with a dict-valued score as
    # the base for key globbing; samples with NaN-at-root (unscored sentinels)
    # are skipped here and counted toward unscored_samples below.
    base_score = next(
        (s.score for s in sample_scores if isinstance(s.score.value, dict)),
        None,
    )
    resolved_metrics = (
        resolve_glob_metric_keys(metrics, base_score)
        if base_score is not None
        else metrics
    )

    for metric_key, metric_list in resolved_metrics.items():
        # filter scores to a list of scalars with the value of the metric name
        key_scores: list[SampleScore] = []

        ## filter the sample_scores to exclude Nan values, which will not be scored
        ## unscored_samples to note the number of samples that were not scored
        unscored_samples = 0
        scored_samples = 0

        for sample_score in sample_scores:
            value = sample_score.score.value
            # NaN-at-root is the unscored sentinel: count toward unscored_samples
            # and skip without requiring the value to be a dict.
            if isinstance(value, float) and math.isnan(value):
                unscored_samples += 1
                continue
            if isinstance(value, dict):
                if metric_key in value:
                    leaf = value[metric_key]
                    # None (missing) is unscored here, like NaN: per-key
                    # metrics have no missing-value policy, and value_to_float
                    # would otherwise count it as 0.0. Whole-score metrics
                    # such as aggregate() still receive the dict with None.
                    if leaf is None or (isinstance(leaf, float) and math.isnan(leaf)):
                        unscored_samples += 1
                    else:
                        # Convert the score into a simple scalar value to apply metrics
                        metric_score = deepcopy(sample_score)
                        metric_score.score.value = leaf
                        scored_samples += 1
                        key_scores.append(metric_score)
                else:
                    raise TypeError(
                        f"key '{metric_key}' isn't present in the score value dictionary"
                    )
            else:
                raise TypeError(
                    "A dictionary of metrics specified for a non-dictionary score"
                )

        result_metrics: dict[str, EvalMetric] = {}
        for target_metric in metric_list:
            # compute the metric value
            metric_name = registry_log_name(target_metric)
            metric_params = registry_params(target_metric)
            if len(key_scores) > 0:
                value = call_metric(target_metric, key_scores)
            else:
                value = empty_metric_value(target_metric)

            # convert the value to a float (either by expanding the dict or array)
            # or by casting to a float
            group = registry_unqualified_name(target_metric)
            if isinstance(value, Mapping):
                for key, val in value.items():
                    name = metrics_unique_key(
                        f"{metric_name}_{key}", list(result_metrics.keys())
                    )
                    result_metrics[name] = EvalMetric(
                        name=key,
                        group=group,
                        value=cast(float, val),
                        params=metric_params,
                    )
            elif isinstance(value, Sequence) and not isinstance(value, str | bytes):
                for idx, item in enumerate(value):
                    name = metrics_unique_key(
                        f"{metric_name}_{idx}", list(result_metrics.keys())
                    )
                    result_metrics[name] = EvalMetric(
                        name=str(idx),
                        group=group,
                        value=cast(float, item),
                        params=metric_params,
                    )
            else:
                name = metrics_unique_key(metric_name, list(result_metrics.keys()))
                result_metrics[name] = EvalMetric(
                    name=metric_name, value=cast(float, value), params=metric_params
                )

        # create a scorer result for this metric
        # TODO: What if there is separate simple scorer which has a name collision with
        # a score created by this scorer
        results.append(
            EvalScore(
                scorer=scorer_name,
                reducer=reducer_name,
                name=metric_key,
                params=scorer_info.params,
                metadata=scorer_info.metadata
                if len(scorer_info.metadata.keys()) > 0
                else None,
                metrics=result_metrics,
                scored_samples=scored_samples,
                unscored_samples=unscored_samples,
            )
        )
    return results


def call_metric(metric: Metric, sample_scores: list[SampleScore]) -> Value:
    if is_metric_deprecated(metric):
        warn_once(
            logger,
            f"Metric {registry_log_name(metric)} should be updated to take list[SampleScore]. "
            f"Metrics with list[Score] are deprecated.",
        )
        scores = [sample_score.score for sample_score in sample_scores]
        return metric(scores)
    else:
        metric = cast(MetricProtocol, metric)
        return metric(sample_scores)


def empty_metric_value(metric: Metric) -> Value:
    """Value for a metric over zero scored samples (#5150).

    The metric gets its own empty case first: a shaped metric (e.g. grouped)
    reports its degenerate shape, while a metric that raises on empty input
    or returns a non-Mapping scalar falls back to the legacy synthesized NaN.
    An empty Mapping means "no shape to report" and falls back as well, so
    the metric row stays visible the way it was on main.
    """
    try:
        empty_value = call_metric(metric, [])
    except Exception as e:
        warn_once(
            logger,
            f"Metric {registry_log_name(metric)} raised on an empty sample set; "
            f"reporting NaN instead. ({type(e).__name__})",
        )
        return float("Nan")
    if isinstance(empty_value, Mapping) and len(empty_value) > 0:
        return empty_value
    return float("Nan")


def is_metric_deprecated(metric: Metric) -> TypeGuard[MetricDeprecated]:
    """Type guard to check if a metric follows the deprecated signature."""
    try:
        # signature and params
        sig = inspect.signature(metric)
        param_types = get_type_hints(metric)

        # there should be only one param, check it
        first_param = next(iter(sig.parameters.values()), None)
        if first_param is None:
            # No parameters, who knows what this is, treat it as deprecated
            return True

        expected_type: Any = param_types.get(first_param.name, None)

        if expected_type is None or expected_type is Any:
            # no helpful type info, treat it as deprecated
            return True

        # Extract generic base type and arguments to check if it matches list[Score]
        origin = get_origin(expected_type)
        args = get_args(expected_type)

        return origin is list and args == (Score,)
    except (AttributeError, ValueError, TypeError):
        return False


_GLOB_CHARS = frozenset("*?[")


def resolve_glob_metric_keys(
    metrics: dict[str, list[Metric]], base_score: Score
) -> dict[str, list[Metric]]:
    if not isinstance(base_score.value, dict):
        # this value isn't a dictionary (unexpected)
        raise TypeError(
            "A dictionary of metrics was specified for a non-dictionary score. Dictionaries of metrics are only valid when the score value is a dictionary."
        )

    # Expand any metric keys
    resolved_metrics: dict[str, list[Metric]] = {}

    # the value is a dictionary, so go through the dictionary
    # and expand any metric globs into their literal values
    # and apply matching metrics to those keys
    for metric_key, metric_list in metrics.items():
        # compile the key as a glob into a regex and use that to match keys
        key_glob_re = re.compile(fnmatch.translate(metric_key))
        matched = False

        for score_key in base_score.value.keys():
            if key_glob_re.match(score_key):
                matched = True
                # The key matched, so either create a new entry for it and add metrics
                # or add metrics to the existing key
                resolved_metrics.setdefault(score_key, [])
                existing_metrics = [
                    (registry_log_name(m), registry_params(m))
                    for m in resolved_metrics[score_key]
                ]

                # Add metrics that aren't already in the list (same name and params)
                for metric in metric_list:
                    metric_id = (registry_log_name(metric), registry_params(metric))
                    if metric_id not in existing_metrics:
                        resolved_metrics[score_key].append(metric)
                        existing_metrics.append(metric_id)

        # Keep a literal key the base score lacks, so scorers_from_metric_dict
        # reports it as missing instead of silently dropping its metrics
        # (e.g. a misspelled key). Only globs may match nothing.
        if not matched and not _GLOB_CHARS.intersection(metric_key):
            resolved_metrics.setdefault(metric_key, []).extend(metric_list)
    return resolved_metrics


def reduce_scores(
    scores: list[SampleScore], reducer: ScoreReducer
) -> list[SampleScore]:
    """Reduce each sample's epoch scores to one score.

    Excluded epochs (`score_is_excluded()`) are left out, so the sample
    reduces, sample metadata included, as if they had not run. When every
    epoch is excluded the reducer is not called and the sample reduces to its
    first excluded score, which counts as unscored.
    """
    # Group the scores by sample_id
    grouped_scores: dict[str, list[SampleScore]] = defaultdict(list)
    for sample_score in scores:
        if sample_score.sample_id is not None:
            grouped_scores[str(sample_score.sample_id)].append(sample_score)

    # reduce the scores
    reduced_scores: list[SampleScore] = []
    for scores in grouped_scores.values():
        kept = [score for score in scores if not score_is_excluded(score.score)]
        if kept:
            reduced = reducer([score.score for score in kept])
            first = kept[0]
        else:
            first = scores[0]
            reduced = first.score.model_copy(update={"history": []})
        reduced_scores.append(
            SampleScore(
                sample_id=first.sample_id,
                sample_metadata=first.sample_metadata,
                score=reduced,
            )
        )

    return reduced_scores


def metrics_unique_key(key: str, existing: list[str]) -> str:
    if key not in existing:
        return key
    else:
        key_index = 2
        pattern = re.compile(f"{re.escape(key)}(\\d+)")
        for existing_key in existing:
            match = pattern.match(existing_key)
            index = int(match.group(1)) if match else None
            if index and (index >= key_index):
                key_index = index + 1
        return f"{key}{key_index}"


def with_suffix(prefix: str, suffix: str) -> str:
    return prefix + "-" + suffix
