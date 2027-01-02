import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from logging import getLogger
from typing import (
    Any,
    Callable,
    Literal,
    ParamSpec,
    Protocol,
    Type,
    Union,
    cast,
    overload,
    runtime_checkable,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.annotated_handlers import GetJsonSchemaHandler
from pydantic_core import CoreSchema

from inspect_ai._util.constants import DESERIALIZING
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.metadata import MT, metadata_as
from inspect_ai._util.registry import (
    ARG_DECODER_KEY,
    RegistryInfo,
    create_registry_object,
    is_registry_object,
    register_arg_decoder,
    registry_add,
    registry_info,
    registry_name,
    registry_params,
    registry_tag,
)
from inspect_ai._util.text import is_finite_number
from inspect_ai.log._edit import ProvenanceData

logger = getLogger(__name__)

CORRECT = "C"
"""Value to assign for correct answers."""

INCORRECT = "I"
"""Value to assign for incorrect answers."""

PARTIAL = "P"
"""Value to assign for partial credit."""

NOANSWER = "N"
"""Value to assign for no answer or refusal to answer."""

ScoreReason = Literal[
    # model under test
    "invalid_response_format",  # output unparseable / violates requested format
    "refusal",  # detected refusal to answer
    "no_response",  # empty completion
    # measurement instrument
    "grader_failed",  # grader model failed (unparseable verdict, refusal, schema mismatch)
    "scoring_failed",  # scorer could not run (missing logprobs, invalid config, no subscores)
    # operator decision
    "excluded",  # excluded from scoring; the value is NaN
    "zeroed",  # scored as an empty attempt
]
"""Standard machine-readable reasons for abnormal scores.

The first group attributes the failure to the model under test (kept
fine-grained — refusal rate is a first-class quantity, distinct from format
violations); the second to the measurement instrument, split by whether a
grader model failed or the scorer itself could not run; the third to an
operator who edited the score after the eval. Any custom string is also
legal; the detail behind a coarse value belongs in `explanation`.
"""


Value = Union[
    str | int | float | bool,
    Sequence[str | int | float | bool],
    Mapping[str, str | int | float | bool | None],
]
"""Value provided by a score.

Use the methods of `Score` to easily treat
the `Value` as a simple scalar of various types.
"""

UNCHANGED: Literal["UNCHANGED"] = "UNCHANGED"
"""Sentinel value to indicate an unchanged field in score edits."""


def _is_full_selection(value: Any) -> bool:
    """Whether a Pydantic selection value fully selects a field.

    Pydantic treats ``True`` and ``Ellipsis`` as "fully selected"; other
    values only partially select a value.
    """
    return value is True or value is ...


def _selection_includes_field(field_name: str, selection: Any) -> bool:
    """Whether a Pydantic ``include`` selection keeps ``field_name``.

    ``include`` uses membership, not truthiness: ``include={"reason": False}``
    still emits ``reason``. ``__all__`` is a default for every field, so its
    presence keeps all fields.
    """
    if selection is None:
        return True
    return field_name in selection or "__all__" in selection


def _selection_excludes_field(field_name: str, selection: Any) -> bool:
    """Whether a Pydantic ``exclude`` selection fully drops ``field_name``.

    ``exclude`` uses truthiness: ``exclude={"reason": False}`` keeps the field,
    and ``exclude={"reason": {"nested": True}}`` only partially selects a
    mapping value, which has no effect on a scalar. A field-level entry
    overrides ``__all__``.
    """
    if selection is None:
        return False
    if isinstance(selection, Mapping):
        if field_name in selection:
            return _is_full_selection(selection[field_name])
        return _is_full_selection(selection.get("__all__"))
    return field_name in selection or "__all__" in selection


class ScoreEdit(BaseModel):
    """A single edit to a score."""

    model_config = ConfigDict(ser_json_inf_nan="constants")

    value: Value | Literal["UNCHANGED"] = "UNCHANGED"
    """New value for the score, or UNCHANGED to keep current value."""

    answer: str | None | Literal["UNCHANGED"] = "UNCHANGED"
    """New answer for the score, or UNCHANGED to keep current answer."""

    explanation: str | None | Literal["UNCHANGED"] = "UNCHANGED"
    """New explanation for the score, or UNCHANGED to keep current explanation."""

    reason: ScoreReason | str | None | Literal["UNCHANGED"] = "UNCHANGED"
    """New reason for the score, or UNCHANGED to keep current reason."""

    metadata: dict[str, Any] | Literal["UNCHANGED"] = "UNCHANGED"
    """New metadata for the score, or UNCHANGED to keep current metadata.

    A metadata dict *replaces* `Score.metadata` rather than merging into it, so
    keys recorded by the scorer (e.g. `reason`, or a model grader's `grading`
    transcript) are no longer part of the current metadata unless the edit
    repeats them. The pre-edit dict remains available via `Score.history`.
    """

    provenance: ProvenanceData | None = None
    """Provenance data for this edit. None indicates this is the original score."""

    @model_validator(mode="before")
    @classmethod
    def _missing_field_is_none(cls, data: Any, info: ValidationInfo) -> Any:
        """Read a field missing from a persisted edit as None, not UNCHANGED.

        Logs are written with ``exclude_none``, which drops None fields, while
        UNCHANGED is always written out. So when deserializing a log, a missing
        ``answer`` or ``explanation`` can only have been None. ``reason`` is
        left alone: edits written before it existed (#4629) have no ``reason``
        key and mean UNCHANGED, which a dropped None can't be told apart from.
        """
        if (
            isinstance(data, dict)
            and isinstance(info.context, dict)
            and info.context.get(DESERIALIZING, False)
        ):
            return {"answer": None, "explanation": None} | data
        return data

    @model_serializer(mode="wrap")
    def _serialize_score_edit(
        self,
        handler: SerializerFunctionWrapHandler,
        info: SerializationInfo,
    ) -> dict[str, Any]:
        """Preserve explicitly cleared fields through normal serialization.

        A nullable field set to ``None`` means clear the value, while a missing
        field in a legacy edit can mean ``UNCHANGED``. Log writers use
        ``exclude_none=True``, so restore explicitly supplied ``None`` values
        after the normal serializer has removed them unless the caller excluded
        or omitted the field.
        """
        data = cast(dict[str, Any], handler(self))

        for field_name in ("answer", "explanation", "reason"):
            included = _selection_includes_field(field_name, info.include)
            excluded = _selection_excludes_field(field_name, info.exclude)
            if (
                field_name in self.model_fields_set
                and getattr(self, field_name) is None
                and included
                and not excluded
            ):
                data[field_name] = None

        return data

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> dict[str, Any]:
        """Keep the model schema from reflecting the wrapped serializer's return."""
        schema = cast(dict[str, Any], core_schema)
        serialization = schema.get("serialization")
        if isinstance(serialization, dict):
            serialization = dict(serialization)
            serialization.pop("return_schema", None)
            schema = {**schema, "serialization": serialization}
        return handler(cast(CoreSchema, schema))


class Score(BaseModel):
    """Score generated by a scorer."""

    # Non-finite floats (the NaN unscored sentinel) serialize as JSON constants
    # rather than null. Pydantic reads this setting from the dump-root model only,
    # so every score-bearing wire root repeats it (see design/nan-serialization.md).
    model_config = ConfigDict(ser_json_inf_nan="constants")

    value: Value
    """Score value."""

    answer: str | None = Field(default=None)
    """Answer extracted from model output (optional)"""

    explanation: str | None = Field(default=None)
    """Explanation of score (optional)."""

    reason: ScoreReason | str | None = Field(default=None)
    """Machine-readable reason for an abnormal score (optional)."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional metadata related to the score"""

    history: list[ScoreEdit] = Field(default_factory=list)
    """Edit history - users can access intermediate states."""

    @field_validator("value", mode="before")
    @classmethod
    def _tuple_value_as_list(cls, value: Any) -> Any:
        """Store a tuple value as a list.

        `Value` accepts any sequence, but the reducers and `Score.as_list()`
        recognise only lists (a mapping is already stored as a dict), and a
        score read back from a log is always a list.
        """
        return list(value) if isinstance(value, tuple) else value

    @model_validator(mode="before")
    @classmethod
    def _lift_unscored_reason(cls, data: Any) -> Any:
        """Lift legacy ``metadata["unscored_reason"]`` into ``reason``.

        Logs written before ``reason`` existed (#4048, 0.3.245+) record the
        grade-parse failure mode in metadata. Read it into the field so new
        readers see one channel; the metadata key is left in place so that
        round-tripped logs don't differ.
        """
        if (
            isinstance(data, dict)
            and data.get("reason") is None
            and isinstance(data.get("metadata"), dict)
            and data["metadata"].get("unscored_reason") is not None
        ):
            data = {**data, "reason": data["metadata"]["unscored_reason"]}
        return data

    @classmethod
    def unscored(
        cls,
        *,
        reason: ScoreReason | str | None = None,
        answer: str | None = None,
        explanation: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> "Score":
        """Construct a Score that is preserved but excluded from metrics and reducers.

        Use this when a scorer cannot produce a value for a sample but you
        still want to record context (reason, answer, explanation, metadata).
        Sets `value` to NaN, which is the canonical sentinel that aggregate
        metrics and reducers skip.
        """
        return cls(
            value=float("nan"),
            reason=reason,
            answer=answer,
            explanation=explanation,
            metadata=metadata,
        )

    @property
    def text(self) -> str:
        """Read the score as text."""
        return self.as_str()

    def as_str(self) -> str:
        """Read the score as a string."""
        return str(self._as_scalar())

    def as_int(self) -> int:
        """Read the score as an integer."""
        return int(self._as_scalar())

    def as_float(self) -> float:
        """Read the score as a float."""
        return float(self._as_scalar())

    def as_bool(self) -> bool:
        """Read the score as a boolean."""
        return bool(self._as_scalar())

    def as_list(self) -> list[str | int | float | bool]:
        """Read the score as a list."""
        if isinstance(self.value, list):
            return self.value
        else:
            raise ValueError("This score is not a list")

    def as_dict(self) -> dict[str, str | int | float | bool | None]:
        """Read the score as a dictionary."""
        if isinstance(self.value, dict):
            return self.value
        else:
            raise ValueError("This score is not a dictionary")

    def _as_scalar(self) -> str | int | float | bool:
        if isinstance(self.value, str | int | float | bool):
            return self.value
        else:
            raise ValueError("This score is not a scalar")


def score_is_excluded(score: Score) -> bool:
    """Whether an operator excluded the score.

    True when `reason` is `"excluded"` and the value is a float NaN at the
    root. Epoch reduction leaves such scores out.
    """
    return (
        score.reason == "excluded"
        and isinstance(score.value, float)
        and math.isnan(score.value)
    )


class Reference(BaseModel):
    """Reference from a score to content in the scored transcript.

    References are stored as a list of dicts under a score's
    `metadata["scanner_references"]` key. Inspect View identifies scanner
    scores by the presence of that key and renders cites in the score's
    explanation (e.g. `[M22]`) as links to the referenced content.
    """

    type: Literal["message", "event"]
    """Reference type."""

    cite: str | None = Field(default=None)
    """Cite text used when the entity was referenced (optional).

    For example, a model may have pointed to a message using something like [M22], which is the cite.
    """

    id: str
    """Reference id (message or event id)"""


class SampleScore(BaseModel):
    """Score for a Sample."""

    score: Score
    """A score"""

    sample_id: str | int | None = Field(default=None)
    """A sample id"""

    sample_metadata: dict[str, Any] | None = Field(default=None)
    """Metadata from the sample"""

    def sample_metadata_as(self, metadata_cls: Type[MT]) -> MT | None:
        """Pydantic model interface to sample metadata.

        Args:
          metadata_cls: Pydantic model type

        Returns:
          BaseModel: Instance of metadata_cls bound to sample metadata.
        """
        if self.sample_metadata is not None:
            return metadata_as(self.sample_metadata, metadata_cls)
        else:
            return None

    scorer: str | None = Field(default=None)
    """Registry name of scorer that created this score."""


ValueToFloat = Callable[[Value], float]
"""Function used by metrics to translate from a Score value to a float value."""

VALUE_TO_FLOAT_DECODER = "value_to_float"
"""Name under `ARG_DECODER_KEY` of the decoder that rebuilds a converter."""

VALUE_TO_FLOAT_ARG_KEYS = ("correct", "incorrect", "partial", "noanswer")
"""Keyword names that `value_to_float()` records and its decoder reads."""


UNREPLAYABLE_SENTINEL_KEY = "__inspect_unreplayable_sentinel__"
"""Recorded sentinel value whose original cannot be compared after a log round trip."""


def _replayable_scalar(value: Any) -> bool:
    """Whether a scalar sentinel compares the same after a saved log round trip."""
    if type(value) in (str, int, bool):
        return True
    return type(value) is float and math.isfinite(value)


def _replayable_sentinel(value: Any) -> bool:
    """Whether a sentinel survives a saved log round trip with the same comparison.

    Strings, integers, booleans, finite floats and flat dictionaries with
    string keys holding those values or null compare the same after a saved
    log round trip. A null sentinel, a nested dictionary, a list or tuple, a
    mapping subclass and a non-finite float do not.
    """
    if _replayable_scalar(value):
        return True
    if type(value) is dict:
        if UNREPLAYABLE_SENTINEL_KEY in value:
            return False
        return all(
            isinstance(key, str) and (item is None or _replayable_scalar(item))
            for key, item in value.items()
        )
    return False


def _recorded_sentinel(value: Any) -> Any:
    """A sentinel as saved in the log, tagged to refuse replay when it cannot be compared."""
    if _replayable_sentinel(value):
        return value
    return {UNREPLAYABLE_SENTINEL_KEY: type(value).__name__}


def value_to_float(
    correct: Value = CORRECT,
    incorrect: Value = INCORRECT,
    partial: Value = PARTIAL,
    noanswer: Value = NOANSWER,
) -> ValueToFloat:
    """Create a ValueToFloat function.

    Create a ValueToFloat function that maps scalar values of
    different types into floats. For strings, common boolean
    representations (e.g. 'yes', 'no', 'true', 'false') are
    mapped to 1 and 0. In addition, the specified correct,
    incorrect, partial, and noanswer values (by default "C"
    "I", "P", and "N") are mapped to 1, 0, 0.5, and 0. Note that
    those are the default literal values, but they can be
    customized. Strings with only numbers are converted, and
    numeric values are cast to float. Arrays, dictionaries, and
    `None` give a warning and return 0.

    Inspect does not pass a `None` dictionary value to the metrics
    applied to that key: it is counted as unscored, like NaN. To
    count a missing value as 0, use `aggregate(on_missing="zero")`.

    The mapping uses ``==``, so a numeric or boolean input that
    compares equal to a sentinel is mapped even when its type
    differs (e.g. ``True == 1.0``). Score reducers apply the
    returned function to the elements of list and dict values,
    so custom numeric sentinels also map matching elements
    inside those containers.

    A sentinel that cannot replay faithfully from a saved log is recorded as
    an unreplayable marker, and rebuilding that converter raises
    ``ValueError``. Saved-log replay supports strings, integers, booleans,
    finite floats and flat dictionaries with string keys holding those values
    or ``None``: use one of those as a sentinel.

    Args:
       correct (Value): Value that represents a correct answer (1)
       incorrect (Value): Value that represents an incorrect answer (0)
       partial (Value): Value to assign partial credit for (0.5)
       noanswer (Value): Value for refusals to answer (0)

    Returns:
        ValueToFloat function.
    """

    def to_float(value: Value) -> float:
        # check the (possibly numeric) correct/incorrect/partial/noanswer values
        # before the numeric cast below, otherwise numeric custom values are
        # cast to float and passed through rather than mapped to 1/0.5/0
        if value == correct:
            return 1.0
        elif value == partial:
            return 0.5
        elif value == incorrect or value == noanswer:
            return 0.0
        elif isinstance(value, int | float | bool):
            return float(value)
        elif isinstance(value, str):
            value = value.lower()
            if value in ["yes", "true"]:
                return 1.0
            elif value in ["no", "false"]:
                return 0.0
            elif is_finite_number(value):
                return float(value)

        # couldn't extract a value
        logger.warning(f"Unable to convert value to float: {value}")
        return 0.0

    # recorded in logs as its arguments (not its name) so a log can rebuild it
    params = dict(
        correct=_recorded_sentinel(correct),
        incorrect=_recorded_sentinel(incorrect),
        partial=_recorded_sentinel(partial),
        noanswer=_recorded_sentinel(noanswer),
    )
    setattr(
        to_float,
        "_repr_params_",
        lambda: {ARG_DECODER_KEY: VALUE_TO_FLOAT_DECODER, "params": params},
    )
    return to_float


def _value_to_float_from_args(params: dict[str, Any]) -> ValueToFloat:
    """Rebuild a converter recorded by `value_to_float()` from its arguments.

    Requires exactly the four recorded parameters and replayable sentinel
    values, so an untrusted log cannot pass anything else to the constructor.
    Sentinels that cannot compare the same after a saved log round trip are
    rejected: a list, tuple or mapping subclass, a top-level null, a
    dictionary that is not flat, and a non-finite float. Replaying such a
    comparison can change the metric in either direction.
    """
    if set(params) != set(VALUE_TO_FLOAT_ARG_KEYS):
        raise ValueError(
            "a recorded value_to_float() in a saved log must have exactly the "
            f"parameters {', '.join(VALUE_TO_FLOAT_ARG_KEYS)}"
        )
    for key in VALUE_TO_FLOAT_ARG_KEYS:
        if not _replayable_sentinel(params[key]):
            raise ValueError(
                f"value_to_float() sentinel '{key}' cannot be compared faithfully "
                "across a saved log round trip: saved-log replay supports "
                "strings, integers, booleans, finite floats and flat "
                "dictionaries with string keys holding those values or null. "
                "Use one of those sentinels, or recompute from the original task."
            )
    return value_to_float(**params)


register_arg_decoder(VALUE_TO_FLOAT_DECODER, _value_to_float_from_args)


@runtime_checkable
class MetricDeprecated(Protocol):
    def __call__(self, scores: list[Score]) -> Value: ...


@runtime_checkable
class MetricProtocol(Protocol):
    def __call__(self, scores: list[SampleScore]) -> Value:
        r"""Compute a metric on a list of scores.

        Args:
          scores: List of scores.

        Returns:
          Metric value

        Examples:
          ```python
          @metric
          def mean() -> Metric:
              def metric(scores: list[SampleScore]) -> Value:
                  return np.mean([score.score.as_float() for score in scores]).item()
              return metric
          ```
        """
        ...


Metric = MetricProtocol | MetricDeprecated
"""Metric protocol.

The Metric signature changed in release v0.3.64. Both
the previous and new signatures are supported -- you
should use `MetricProtocol` for new code as the
depreacated signature will eventually be removed.
"""


P = ParamSpec("P")


@dataclass(frozen=True)
class MetricSpec:
    """Scorer specification used to (re-)create scorers."""

    metric: str
    """Metric name"""

    args: dict[str, Any] = field(default_factory=dict)
    """Metric arguments."""


def metric_register(
    metric: Callable[P, Metric],
    name: str = "",
    metadata: dict[str, Any] | None = None,
) -> Callable[P, Metric]:
    r"""Register a function or class as a metric.

    Args:
        metric (MetricType):
            Function that returns a Metric or class
            deriving fromMetric
        name (str): Name of metric (Optional, defaults to object name)
        metadata (dict[str,Any]): Additional values to serialize in metadata.

    Returns:
        Metric type with registry attributes.
    """
    metric_name = name if name else getattr(metric, "__name__")
    registry_add(
        metric,
        RegistryInfo(
            type="metric",
            name=metric_name,
            metadata=metadata if metadata is not None else {},
        ),
    )
    return metric


def metric_create(name: str, /, **kwargs: Any) -> Metric:
    r"""Create a Metric based on its registered name.

    Metrics can be functions that return a Metric or classes
    deriving from Metric

    Args:
        name (str): Name of metric (Optional, defaults to object name)
        **kwargs (dict): Optional creation arguments for the metric

    Returns:
        Metric with registry info attribute
    """
    # name is positional-only and creation args are passed as a dict so that
    # a metric factory kwarg named `name` (replayed from a log) can't collide
    # with our own or registry_create's `name` parameter.
    return cast(Metric, create_registry_object("metric", name, kwargs))


def to_metric_specs(
    metrics: list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]],
) -> list[MetricSpec | dict[str, list[MetricSpec]]] | dict[str, list[MetricSpec]]:
    if isinstance(metrics, list):
        result: list[MetricSpec | dict[str, list[MetricSpec]]] = []
        for metric_item in metrics:
            if isinstance(metric_item, dict):
                # It's a dict of metric groups
                result.append(
                    {
                        k: [as_metric_spec(v) for v in metric_list]
                        for k, metric_list in metric_item.items()
                    }
                )
            else:
                # It's a direct metric
                result.append(as_metric_spec(metric_item))
        return result
    else:
        return {
            k: [as_metric_spec(v) for v in metric_list]
            for k, metric_list in metrics.items()
        }


def as_metric_spec(metric: Metric) -> MetricSpec:
    if not is_registry_object(metric):
        raise PrerequisiteError(
            f"The metric {getattr(metric, '__name__', '<unknown>')} was not created by a function decorated with @metric so cannot be recorded."
        )
    return MetricSpec(metric=registry_info(metric).name, args=registry_params(metric))


MetricScores = Literal["auto", "reduced", "unreduced"]
"""Epoch-reduction contract for a metric's ``scores`` input.

``"auto"`` (default): legacy behavior, using reduced scores unless reducers are
explicitly disabled. ``"reduced"``: one score per sample after applying the
configured ``ScoreReducer``. ``"unreduced"``: one score per sample per epoch
(each epoch is an independent observation).
"""

METRIC_SCORES = "scores"


def metric_scores(metric: Metric) -> MetricScores:
    """Read the declared ``scores`` mode for a metric instance."""
    mode = registry_info(metric).metadata.get(METRIC_SCORES, "auto")
    return cast(MetricScores, mode)


@overload
# type: ignore
def metric(name: Callable[P, Metric]) -> Callable[P, Metric]: ...


@overload
def metric(
    name: str | None = None, *, scores: MetricScores = "auto"
) -> Callable[[Callable[P, Metric]], Callable[P, Metric]]: ...


def metric(
    name: str | Callable[P, Metric] | None = None,
    *,
    scores: MetricScores = "auto",
) -> Callable[[Callable[P, Metric]], Callable[P, Metric]] | Callable[P, Metric]:
    r"""Decorator for registering metrics.

    Args:
      name: Optional name for metric. If the decorator has no name
        argument then the name of the underlying MetricType
        will be used to automatically assign a name.
      scores: Epoch-reduction contract for the metric's ``scores`` input.
        ``"auto"`` (default) preserves legacy behavior, receiving reduced
        scores unless reducers are explicitly disabled. ``"reduced"`` requires
        one score per sample after the configured ``ScoreReducer`` runs.
        ``"unreduced"`` receives one score per sample per epoch — use this for
        metrics that treat each epoch as an independent observation (e.g.
        ``frequency()``).

    Examples:
      ```python
      @metric
      def mean() -> Metric:
          def metric(scores: list[SampleScore]) -> Value:
              return np.mean([score.score.as_float() for score in scores]).item()
          return metric
    ```
    """
    metadata = {} if scores == "auto" else {METRIC_SCORES: scores}

    # create_metric_wrapper:
    #  (a) Add the MetricType to the registry using the appropriately
    #      package-namespaced name
    #  (b) Ensure that instances of Metric created by MetricType also
    #      carry registry info.
    def create_metric_wrapper(
        metric_type: Callable[P, Metric], name: str | None = None
    ) -> Callable[P, Metric]:
        metric_name = registry_name(
            metric_type, name if name else getattr(metric_type, "__name__")
        )

        def metric_wrapper(*args: P.args, **kwargs: P.kwargs) -> Metric:
            metric = metric_type(*args, **kwargs)
            registry_tag(
                metric_type,
                metric,
                RegistryInfo(type="metric", name=metric_name, metadata=metadata),
                *args,
                **kwargs,
            )
            return metric

        return metric_register(metric_wrapper, metric_name, metadata=metadata)

    # bare @metric: name is the metric_type
    if callable(name):
        return create_metric_wrapper(name)

    # @metric(...) with optional name and/or scores
    def wrapper(metric_type: Callable[P, Metric]) -> Callable[P, Metric]:
        return create_metric_wrapper(metric_type, name)

    return wrapper
