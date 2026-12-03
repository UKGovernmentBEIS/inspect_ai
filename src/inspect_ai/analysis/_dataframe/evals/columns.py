from datetime import datetime
from typing import Any, Callable, Mapping, Type, cast

from jsonpath_ng import JSONPath  # type: ignore
from pydantic import JsonValue
from typing_extensions import override

from inspect_ai.log._log import EvalLog

from ..columns import Column, ColumnType, JsonLike
from ..extract import list_as_str, remove_namespace
from ..validate import resolved_schema
from .extract import (
    eval_log_headline_metric,
    eval_log_headline_name,
    eval_log_headline_score,
    eval_log_headline_stderr,
    eval_log_headline_value,
    eval_log_location,
    eval_log_scores_dict,
    eval_log_task_display_name,
    eval_log_total_samples,
)


class EvalColumn(Column):
    """Column which maps to `EvalLog`."""

    def __init__(
        self,
        name: str,
        *,
        path: str | JSONPath | Callable[[EvalLog], JsonLike],
        required: bool = False,
        default: JsonValue | None = None,
        type: Type[ColumnType] | None = None,
        value: Callable[[JsonValue], JsonValue] | None = None,
    ) -> None:
        super().__init__(
            name=name,
            path=path if not callable(path) else None,
            required=required,
            default=default,
            type=type,
            value=value,
        )
        self._extract_eval = (
            cast(Callable[[EvalLog], JsonValue], path) if callable(path) else None
        )

    @override
    def path_schema(self) -> Mapping[str, Any]:
        return self.schema

    schema = resolved_schema(EvalLog)


EvalId: list[Column] = [
    EvalColumn("eval_id", path="eval.eval_id", required=True),
]
"""Eval id column."""

EvalLogPath: list[Column] = [
    EvalColumn("log", path=eval_log_location, required=True),
]
"""Eval log column."""

EvalInfo: list[Column] = [
    EvalColumn("eval_set_id", path="eval.eval_set_id"),
    EvalColumn("run_id", path="eval.run_id", required=True),
    EvalColumn("task_id", path="eval.task_id", required=True),
    *EvalLogPath,
    EvalColumn("created", path="eval.created", type=datetime, required=True),
    EvalColumn("tags", path="tags", default="", value=list_as_str),
    EvalColumn("git_origin", path="eval.revision.origin"),
    EvalColumn("git_commit", path="eval.revision.commit"),
    EvalColumn("packages", path="eval.packages"),
    EvalColumn("metadata", path="metadata"),
]
"""Eval basic information columns."""

EvalTask: list[Column] = [
    EvalColumn("task_name", path="eval.task", required=True, value=remove_namespace),
    EvalColumn("task_display_name", path=eval_log_task_display_name),
    EvalColumn("task_description", path="eval.task_description"),
    EvalColumn("task_version", path="eval.task_version", required=True),
    EvalColumn("task_file", path="eval.task_file"),
    EvalColumn("task_attribs", path="eval.task_attribs"),
    EvalColumn("task_arg_*", path="eval.task_args"),
    EvalColumn("solver", path="eval.solver"),
    EvalColumn("solver_args", path="eval.solver_args"),
    EvalColumn("sandbox_type", path="eval.sandbox.type"),
    EvalColumn("sandbox_config", path="eval.sandbox.config"),
]
"""Eval task configuration columns."""

EvalModel: list[Column] = [
    EvalColumn("model", path="eval.model", required=True),
    EvalColumn("model_base_url", path="eval.model_base_url"),
    EvalColumn("model_args", path="eval.model_args"),
    EvalColumn("model_generate_config", path="eval.model_generate_config"),
    EvalColumn("model_roles", path="eval.model_roles"),
]
"""Eval model columns."""

EvalDataset: list[Column] = [
    EvalColumn("dataset_name", path="eval.dataset.name"),
    EvalColumn("dataset_location", path="eval.dataset.location"),
    EvalColumn("dataset_samples", path="eval.dataset.samples"),
    EvalColumn("dataset_sample_ids", path="eval.dataset.sample_ids"),
    EvalColumn("dataset_shuffled", path="eval.dataset.shuffled"),
]
"""Eval dataset columns."""

EvalConfiguration: list[Column] = [
    EvalColumn("epochs", path="eval.config.epochs"),
    EvalColumn("epochs_reducer", path="eval.config.epochs_reducer"),
    EvalColumn("approval", path="eval.config.approval"),
    EvalColumn("review", path="eval.config.review"),
    EvalColumn("sentinel", path="eval.config.sentinel"),
    EvalColumn("message_limit", path="eval.config.message_limit"),
    EvalColumn("token_limit", path="eval.config.token_limit"),
    EvalColumn("token_limit_type", path="eval.config.token_limit_type"),
    EvalColumn("turn_limit", path="eval.config.turn_limit"),
    EvalColumn("time_limit", path="eval.config.time_limit"),
    EvalColumn("working_limit", path="eval.config.working_limit"),
]
"""Eval configuration columns."""

EvalResults: list[Column] = [
    EvalColumn("status", path="status", required=True),
    EvalColumn("error_message", path="error.message"),
    EvalColumn("error_traceback", path="error.traceback"),
    EvalColumn("total_samples", path=eval_log_total_samples),
    EvalColumn("completed_samples", path="results.completed_samples"),
    EvalColumn("score_headline_name", path=eval_log_headline_name),
    EvalColumn("score_headline_score", path=eval_log_headline_score),
    EvalColumn("score_headline_metric", path=eval_log_headline_metric),
    EvalColumn("score_headline_value", path=eval_log_headline_value),
    EvalColumn("score_headline_stderr", path=eval_log_headline_stderr),
]
"""Eval results columns."""

EvalScores: list[Column] = [
    EvalColumn("score_*_*", path=eval_log_scores_dict),
]
"""Eval scores (one score/metric per-columns)."""

EvalSentinelStats: list[Column] = [
    EvalColumn("sentinel_stats", path="stats.sentinel_stats"),
]
"""Eval sentinel stats (added up over the samples whose stats are complete)."""

EvalColumns: list[Column] = (
    EvalInfo
    + EvalTask
    + EvalModel
    + EvalDataset
    + EvalConfiguration
    + EvalResults
    + EvalScores
)
"""Default columns to import for `evals_df()`."""
