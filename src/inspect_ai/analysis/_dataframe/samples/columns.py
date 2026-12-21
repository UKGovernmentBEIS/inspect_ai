from typing import Any, Callable, Mapping, Type, TypeVar, cast

from jsonpath_ng import JSONPath  # type: ignore
from pydantic import JsonValue
from typing_extensions import override

from inspect_ai.log._log import EvalSample, EvalSampleSummary

from ..columns import Column, ColumnType, JsonLike
from ..extract import list_as_str, score_details, score_values
from ..validate import resolved_schema
from .extract import (
    sample_input_as_str,
    sample_messages_as_str,
    sample_path_requires_full,
    sample_total_fallbacks,
    sample_total_tokens,
)

S = TypeVar("S", bound=EvalSampleSummary | EvalSample)


class SampleColumn(Column):
    """Column which maps to `EvalSample` or `EvalSampleSummary`."""

    def __init__(
        self,
        name: str,
        *,
        path: str | JSONPath | Callable[[S], JsonLike],
        required: bool = False,
        default: JsonValue | None = None,
        type: Type[ColumnType] | None = None,
        value: Callable[[JsonValue], JsonValue] | None = None,
        full: bool | None = None,
    ) -> None:
        super().__init__(
            name=name,
            path=path if not callable(path) else None,
            required=required,
            default=default,
            type=type,
            value=value,
        )
        self._extract_sample = (
            cast(Callable[[EvalSampleSummary | EvalSample], JsonValue], path)
            if callable(path)
            else None
        )
        if full is None:
            self._full = sample_path_requires_full(path)
        else:
            self._full = full

    @override
    def path_schema(self) -> Mapping[str, Any]:
        if self._full:
            return self.full_schema
        else:
            return self.summary_schema

    summary_schema = resolved_schema(EvalSampleSummary)
    full_schema = resolved_schema(EvalSample)


SampleSummary: list[Column] = [
    SampleColumn("id", path="id", required=True, type=str),
    SampleColumn("epoch", path="epoch", required=True),
    SampleColumn("input", path=sample_input_as_str, required=True),
    SampleColumn("choices", path="choices", full=False),
    SampleColumn("target", path="target", required=True, value=list_as_str),
    SampleColumn("description", path="description"),
    SampleColumn("metadata_*", path="metadata"),
    SampleColumn("score_*", path="scores", value=score_values),
    SampleColumn("model_usage", path="model_usage"),
    SampleColumn("total_tokens", path=sample_total_tokens),
    SampleColumn("total_time", path="total_time"),
    SampleColumn("working_time", path="working_time"),
    SampleColumn("message_count", path="message_count", default=None),
    SampleColumn("turn_count", path="turn_count", default=None),
    SampleColumn("token_limit_usage", path="token_limit_usage", default=None),
    SampleColumn("error", path="error", default=""),
    SampleColumn("limit", path="limit"),
    SampleColumn("limit_reason", path="limit_reason", default=None),
    SampleColumn("retries", path="retries"),
    SampleColumn("fallbacks", path=sample_total_fallbacks),
]
"""Sample summary columns."""

SampleMessages: list[Column] = [
    SampleColumn("messages", path=sample_messages_as_str, required=True, full=True)
]
"""Sample messages as a string."""

SampleSentinelStats: list[Column] = [
    SampleColumn("sentinel_stats", path="sentinel_stats"),
]
"""Sample sentinel stats."""

SampleScores: list[Column] = [
    SampleColumn("score_*", path="scores", value=score_values, full=True),
    SampleColumn("score_*", path="scores", value=score_details, full=True),
]
"""Score values, answer, explanation, and metadata."""
