from typing import cast

from inspect_ai._util.path import native_path
from inspect_ai.log._headline import headline_metric
from inspect_ai.log._log import EvalLog, EvalMetric

from ..extract import remove_namespace


def eval_log_location(log: EvalLog) -> str:
    return native_path(log.location)


def eval_log_task_display_name(log: EvalLog) -> str:
    if log.eval.task_display_name is not None:
        return log.eval.task_display_name
    else:
        return cast(str, remove_namespace(log.eval.task))


def eval_log_scores_dict(
    log: EvalLog,
) -> list[dict[str, dict[str, int | float]]] | None:
    if log.results is not None:
        # Disambiguate per metric key, since scorers and score views can share
        # a score name while producing different metrics.
        column_counts: dict[tuple[str, str], dict[str, int]] = {}
        for score in log.results.scores:
            for metric_key in score.metrics:
                scorer_counts = column_counts.setdefault((score.name, metric_key), {})
                scorer_counts[score.scorer] = scorer_counts.get(score.scorer, 0) + 1

        metrics: list[dict[str, dict[str, int | float]]] = []
        for score in log.results.scores:
            score_metrics: dict[str, dict[str, int | float]] = {}
            for metric_key, metric in score.metrics.items():
                scorer_counts = column_counts[(score.name, metric_key)]
                score_key = score.name
                if len(scorer_counts) > 1:
                    score_key = f"{score.scorer}_{score_key}"
                if score.reducer is not None and scorer_counts[score.scorer] > 1:
                    score_key = f"{score_key}_{score.reducer}"
                score_metrics.setdefault(score_key, {})[metric_key] = metric.value
            metrics.append(score_metrics)
        return metrics
    else:
        return None


def eval_log_headline_name(log: EvalLog) -> str | None:
    # the scorer, not the score: this column has always named the scorer, and
    # the two differ for scorers returning a dict of scores. `headline_score`
    # carries the score, which is what tells those apart
    resolved = headline_metric(log)
    return resolved.score.scorer if resolved is not None else None


def eval_log_total_samples(log: EvalLog) -> int | None:
    # results carries the count for ordinary logs; an eval that errored or was
    # cancelled before results were written leaves it absent, so fall back to
    # the header's running count (#5814). None on logs written before the
    # header field existed means unknown.
    if log.results is not None:
        return log.results.total_samples
    return log.total_samples


def eval_log_headline_score(log: EvalLog) -> str | None:
    resolved = headline_metric(log)
    return resolved.score.name if resolved is not None else None


def eval_log_headline_metric(log: EvalLog) -> str | None:
    resolved = headline_metric(log)
    return resolved.name if resolved is not None else None


def eval_log_headline_value(log: EvalLog) -> int | float | None:
    resolved = headline_metric(log)
    return resolved.metric.value if resolved is not None else None


def eval_log_headline_stderr(log: EvalLog) -> float | None:
    resolved = headline_metric(log)
    if resolved is not None and _pooled_stderr_describes(resolved.metric):
        stderr = resolved.score.metrics.get("stderr")
        if stderr is not None:
            return float(stderr.value)

    return None


def _pooled_stderr_describes(metric: EvalMetric) -> bool:
    """Check whether the score's pooled `stderr` describes the headline metric.

    `stderr` is computed over every scored sample. A `grouped()` value computed
    over a subset of them (one group), or from the group values (`all="groups"`),
    has a different standard error, which the log does not carry. The log
    records only the params passed explicitly, so `grouped()`'s defaults are
    applied here.

    Args:
        metric: The resolved headline metric.

    Returns:
        True if the pooled `stderr` covers the same samples as `metric`: any
        metric not produced by `grouped()`, or `grouped()`'s aggregate when it
        is computed over all samples (`all="samples"`). False otherwise.
    """
    if metric.group != "grouped":
        return True
    all_label = metric.params.get("all_label", "all")
    all_mode = metric.params.get("all", "samples")
    return bool(metric.name == all_label and all_mode == "samples")
