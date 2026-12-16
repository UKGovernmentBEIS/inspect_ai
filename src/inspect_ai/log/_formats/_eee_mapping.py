"""Mapping of an eval log to Every Eval Ever (EEE) 0.3.0 files."""

import hashlib
import math
import re
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime
from logging import getLogger
from typing import Any, NamedTuple

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai.log._file import read_eval_log_async
from inspect_ai.log._log import EvalLog, EvalMetric, EvalSample, EvalScore
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
)
from inspect_ai.scorer._metric import Score, Value

from . import _eee_instance_types as eee_rows
from . import _eee_types as eee
from ._common import (
    UnsupportedLogStatus,
    check_writable,
    finite,
    json_string,
    log_samples,
    output_path,
)
from ._reasoning import readable_reasoning
from .eee import EEEFiles, EEEOptions

logger = getLogger(__name__)

EEE_SCHEMA_VERSION = "0.3.0"


async def convert_eee(
    log: str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool,
) -> EEEFiles:
    """Write a log's EEE files (see `write_eee()`)."""
    header = await read_eval_log_async(log, header_only=True)
    _check_status(header, log)
    model = model_identity(header.eval.model, options.model_developer)
    task = registry_unqualified_name(header.eval.task)
    evaluation_id = f"{task}/{model.id.replace('/', '_')}/{header.eval.eval_id}"
    file_uuid = _file_uuid(header.eval.eval_id)
    repo_dir = "/".join(
        ["data", _flatten(task, "task name"), *datastore_model_dir(model)]
    )
    aggregate_path = output_path(output_dir, f"{repo_dir}/{file_uuid}.json")
    samples_repo_path = f"{repo_dir}/{file_uuid}_samples.jsonl"
    samples_path = output_path(output_dir, samples_repo_path)

    results = evaluation_results(header, task)
    row_results = [result for result in results if result.rows]

    async with AsyncFilesystem() as fs:
        with tempfile.TemporaryFile() as rows_file:
            await check_writable(fs, [aggregate_path, samples_path], overwrite)

            detailed: eee.DetailedEvaluationResults | None = None
            if options.instances:
                hasher = hashlib.sha256()
                rows, skipped = 0, 0
                missing: Counter[str] = Counter()
                async for sample in log_samples(log, fs):
                    missing.update(_missing_fields(sample, row_results))
                    sample_rows = instance_rows(
                        sample, row_results, evaluation_id, model.id, task
                    )
                    skipped += len(row_results) - len(sample_rows)
                    for row in sample_rows:
                        line = (row.model_dump_json(exclude_none=True) + "\n").encode()
                        hasher.update(line)
                        rows_file.write(line)
                        rows += 1
                _warn_missing_fields(missing, row_results, log)
                if rows > 0:
                    detailed = eee.DetailedEvaluationResults(
                        format=eee.Format.jsonl,
                        file_path=samples_repo_path,
                        hash_algorithm=eee.HashAlgorithm.sha256,
                        checksum=hasher.hexdigest(),
                        total_rows=rows,
                        additional_details={"skipped_rows": str(skipped)},
                    )
            if detailed is None:
                await _check_no_companion(fs, samples_path)
                if options.instances:
                    logger.warning(
                        f"No EEE instance rows for log {log}: writing the aggregate only."
                    )

            aggregate = eee.EvaluationLog(
                schema_version=EEE_SCHEMA_VERSION,
                evaluation_id=evaluation_id,
                evaluation_timestamp=_unix_seconds(header.eval.created),
                retrieved_timestamp=str(int(time.time())),
                source_metadata=eee.SourceMetadata(
                    source_type=eee.SourceType.evaluation_run,
                    source_organization_name=options.organization_name,
                    evaluator_relationship=eee.EvaluatorRelationship(
                        options.evaluator_relationship
                    ),
                ),
                eval_library=eee.EvalLibrary(
                    name="inspect_ai",
                    version=header.eval.packages.get("inspect_ai", "unknown"),
                    additional_details={"eval_id": header.eval.eval_id},
                ),
                model_info=eee.ModelInfo(
                    name=header.eval.model,
                    id=model.id,
                    developer=model.developer,
                ),
                evaluation_results=[result.result for result in results],
                detailed_evaluation_results=detailed,
            )
            await fs.write_file(
                aggregate_path,
                aggregate.model_dump_json(exclude_none=True, indent=2).encode(),
            )
            if detailed:
                rows_file.seek(0)
                await fs.write_file_streaming(samples_path, rows_file)

    return EEEFiles(aggregate_path, samples_path if detailed else None)


async def _check_no_companion(fs: AsyncFilesystem, samples_path: str) -> None:
    """Refuse an aggregate-only write beside an existing samples file.

    EEE requires an aggregate to declare its samples file, so the pair would
    be invalid. This holds with overwrite too, since conversion never deletes
    a file.
    """
    if await fs.exists(samples_path):
        raise FileExistsError(
            f"Samples file {samples_path} exists, and this conversion writes "
            "the aggregate only, which EEE would reject beside it. Move the "
            "samples file, or choose a fresh output directory."
        )


def _check_status(header: EvalLog, log: str) -> None:
    if header.status != "success" or header.results is None or header.invalidated:
        state = "invalidated" if header.invalidated else f"status '{header.status}'"
        if header.status == "success" and header.results is None:
            state = "no results"
        raise UnsupportedLogStatus(
            f"Log {log} has {state}: EEE converts only a 'success' log that has "
            "results and is not invalidated."
        )


# Model identity ---------------------------------------------------------------

# Providers that are their models' developer.
_PROVIDER_DEVELOPERS = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google",
    "mistral": "MistralAI",
    "grok": "xAI",
    "deepseek": "DeepSeek",
    "moonshot": "Moonshot",
    "meta": "Meta",
    "perplexity": "Perplexity",
}

# Service segments after the provider prefix that do not name the model.
_SERVICE_SEGMENTS = ("azure/", "bedrock/", "vertex/")
_FIREWORKS_PREFIX = re.compile(r"^accounts/[^/]+/(models|routers)/")


class ModelIdentity(NamedTuple):
    id: str
    developer: str | None


def model_identity(model: str, model_developer: str | None) -> ModelIdentity:
    """EEE `model_info.id` and `developer` for an Inspect model name."""
    provider, _, name = model.partition("/")
    if not name:
        provider, name = "", model
    if provider in ("openai-api", "openai-api-completions"):
        name = name.partition("/")[2] or name
    elif provider == "fireworks":
        name = _FIREWORKS_PREFIX.sub("", name)
    if name.startswith(_SERVICE_SEGMENTS):
        name = name.partition("/")[2]

    developer = _PROVIDER_DEVELOPERS.get(provider)
    if "/" in name:
        return ModelIdentity(id=name, developer=developer)
    developer = developer or model_developer
    if developer is None:
        raise ValueError(
            f"Model '{model}' has no developer in its name. Give the model's "
            "developer with --eee-model-developer (EEEOptions.model_developer)."
        )
    return ModelIdentity(id=f"{developer.lower()}/{name}", developer=developer)


_INVALID_PATH_CHARS = re.compile(r'[<>:"\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _path_component(value: str, field: str) -> str:
    """One datastore directory name, by EEE's `datastore_path_components` rule."""
    value = value.strip().replace(":", "_")
    if (
        not value
        or value.lower() == "unknown"
        or value in {".", "..", "data"}
        or "/" in value
        or _INVALID_PATH_CHARS.search(value)
        or value.endswith((".", " "))
        or value.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
    ):
        raise ValueError(f"{field} is not a valid EEE datastore directory: {value!r}")
    return value


def _flatten(value: str, field: str) -> str:
    return "_".join(_path_component(part, field) for part in value.split("/"))


def datastore_model_dir(model: ModelIdentity) -> tuple[str, str]:
    """The `<developer>/<model>` datastore directories for a model id."""
    developer, _, name = model.id.partition("/")
    return _path_component(developer, "model developer"), _flatten(name, "model name")


def _file_uuid(eval_id: str) -> str:
    """A UUID4-shaped file name derived from the log's `eval_id`."""
    digest = hashlib.sha256(eval_id.encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def _unix_seconds(timestamp: str) -> str:
    return str(int(datetime.fromisoformat(timestamp).timestamp()))


# Aggregate results ------------------------------------------------------------

# Metrics whose definition fixes the direction.
_LOWER_IS_BETTER = {"perplexity_per_token", "perplexity_per_seq"}
_UNCERTAINTY_METRICS = {"stderr", "bootstrap_stderr", "std"}


class Result(NamedTuple):
    result: eee.EvaluationResult
    entry: EvalScore
    rows: bool
    """The entry's instance rows go under this result."""
    field: str
    """The field that rows read from a dict-valued score (see `_score_field()`)."""

    @property
    def id(self) -> str:
        assert self.result.evaluation_result_id is not None
        return self.result.evaluation_result_id


def evaluation_results(header: EvalLog, task: str) -> list[Result]:
    """One EEE result per metric of each `results.scores` entry.

    A sample has one score per entry, so it gets one row per entry, under the
    entry's first result that covers all of its samples (see `_covers_entry()`).
    An entry with no such result gives no rows.
    """
    assert header.results is not None
    dataset = header.eval.dataset
    source_data = eee.SourceDataPrivate(
        dataset_name=dataset.name or task,
        source_type="other",
        additional_details={"location": dataset.location} if dataset.location else None,
    )
    results: list[Result] = []
    result_ids: set[str] = set()
    for entry in header.results.scores:
        metrics = {
            key: metric for key, metric in entry.metrics.items() if metric.group is None
        }
        primary = next(
            (
                key
                for name in ("accuracy", "mean")
                for key, m in metrics.items()
                if m.name == name
            ),
            None,
        )
        uncertainty = (
            _uncertainty(metrics)
            if primary and finite(metrics[primary].value) is not None
            else _Uncertainty(None, set())
        )
        has_rows = False
        for key, metric in entry.metrics.items():
            if key in uncertainty.keys:
                continue
            result_id = "/".join(
                [entry.scorer]
                + ([entry.name] if entry.name != entry.scorer else [])
                + ([entry.reducer] if entry.reducer else [])
                + [key]
            )
            if result_id in result_ids:
                raise ValueError(f"Duplicate EEE evaluation_result_id '{result_id}'.")
            result_ids.add(result_id)
            value = finite(metric.value)
            if value is None:
                logger.warning(
                    f"Metric '{result_id}' has value {metric.value}, which EEE "
                    "cannot represent: it gives no EEE result."
                )
                continue
            rows = not has_rows and _covers_entry(metric)
            has_rows = has_rows or rows
            results.append(
                Result(
                    eee.EvaluationResult(
                        evaluation_result_id=result_id,
                        evaluation_name=task,
                        source_data=source_data,
                        metric_config=eee.MetricConfig(
                            metric_name=f"{metric.group}/{metric.name}"
                            if metric.group
                            else metric.name,
                            lower_is_better=_computed_metric(metric)
                            in _LOWER_IS_BETTER,
                        ),
                        score_details=eee.ScoreDetails(
                            score=value,
                            uncertainty=uncertainty.value if key == primary else None,
                        ),
                    ),
                    entry,
                    rows,
                    _score_field(entry, metric),
                )
            )
    return results


_WRAPPED_METRIC = {"grouped": "metric", "aggregate": "agg"}


def _metric_layers(metric: EvalMetric) -> list[tuple[str | None, dict[str, Any]]]:
    """The name and params of each metric in a result, outermost first.

    `grouped()` and `aggregate()` wrap another metric (`params["metric"]`
    and `params["agg"]`), in either order. A result of a metric that returns
    a dict, such as `grouped()`, is named by its label: its metric is `group`.
    """
    layers: list[tuple[str | None, dict[str, Any]]] = [
        (metric.group or metric.name, metric.params)
    ]
    while (key := _WRAPPED_METRIC.get(layers[-1][0] or "")) is not None:
        wrapped = layers[-1][1].get(key)
        if not isinstance(wrapped, dict):
            return [*layers, (None, {})]
        params = wrapped.get("params")
        layers.append((wrapped.get("name"), params if isinstance(params, dict) else {}))
    return layers


def _layer_params(metric: EvalMetric, name: str) -> dict[str, Any] | None:
    """The params of the result's `name` wrapper (see `_metric_layers()`), if any."""
    return next(
        (params for layer, params in _metric_layers(metric) if layer == name), None
    )


def _computed_metric(metric: EvalMetric) -> str | None:
    """The name of the metric that computes a result's value, inside any wrappers."""
    return _metric_layers(metric)[-1][0]


def _score_field(entry: EvalScore, metric: EvalMetric) -> str:
    """The field of a dict-valued score that the entry's rows read.

    The key that `aggregate()` records, alone or wrapped, else the entry name
    (the key of a dict of metrics).
    """
    key = (_layer_params(metric, "aggregate") or {}).get("key")
    return key if isinstance(key, str) else entry.name


def _covers_entry(metric: EvalMetric) -> bool:
    """A metric over all of the entry's samples, other than an uncertainty (alone or wrapped).

    A `grouped()` metric, inside or outside `aggregate()`, covers them only in
    its aggregate (`all`), which it leaves out for `all=False`.
    """
    if _computed_metric(metric) in _UNCERTAINTY_METRICS:
        return False
    grouping = _layer_params(metric, "grouped")
    if grouping is not None:
        return grouping.get("all", "samples") is not False and (
            metric.name == grouping.get("all_label", "all")
        )
    return metric.group is None


class _Uncertainty(NamedTuple):
    value: eee.Uncertainty | None
    keys: set[str]
    """The metric keys that `value` takes; other estimates are their own results."""


def _uncertainty(metrics: dict[str, EvalMetric]) -> _Uncertainty:
    """The first `stderr` (else `bootstrap_stderr`) and the first `std` among `metrics`."""

    def first(name: str) -> tuple[str, float] | None:
        return next(
            (
                (key, value)
                for key, metric in metrics.items()
                if metric.name == name and (value := finite(metric.value)) is not None
            ),
            None,
        )

    stderr, bootstrap, std = first("stderr"), first("bootstrap_stderr"), first("std")
    standard_error = (
        eee.StandardError(value=stderr[1], method="analytic")
        if stderr is not None
        else eee.StandardError(value=bootstrap[1], method="bootstrap")
        if bootstrap is not None
        else None
    )
    used = [estimate for estimate in (stderr or bootstrap, std) if estimate is not None]
    if not used:
        return _Uncertainty(None, set())
    return _Uncertainty(
        eee.Uncertainty(
            standard_error=standard_error,
            standard_deviation=std[1] if std is not None else None,
        ),
        {key for key, _ in used},
    )


# Instance rows ----------------------------------------------------------------

_LETTER_VALUES = {"C": 1.0, "I": 0.0, "P": 0.5, "N": 0.0}


def _entry_value(score: Score | None, field: str) -> Value | None:
    """The raw value of a sample's score, or of its `field` when it is a dict."""
    if score is None:
        return None
    if isinstance(score.value, dict):
        return score.value.get(field)
    return score.value


def _missing_fields(sample: EvalSample, results: list[Result]) -> list[str]:
    """Ids of the given results whose field the sample's dict-valued score lacks."""
    return [
        result.id
        for result in results
        if isinstance(score := (sample.scores or {}).get(result.entry.scorer), Score)
        and isinstance(score.value, dict)
        and score.value.get(result.field) is None
    ]


def score_float(value: Any) -> float | None:
    """A score value as a finite float: `C`/`I`/`P`/`N`, a bool, a number or a numeric string."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, int | float):
        number = float(value)
    elif isinstance(value, str):
        if value in _LETTER_VALUES:
            return _LETTER_VALUES[value]
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _is_correct(value: Value | None, entry: EvalScore, field: str) -> bool:
    """`C` or `True`, or the number 1 when an `accuracy` metric reads `field`.

    Binary scorers use `accuracy`. A graded scorer (for example 1 to 10 with
    `mean()`) does not, so its lowest grade is not correct, even when an
    `accuracy` metric reads another field of the same score.
    """
    if value == "C" or value is True:
        return True
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and value == 1
        and any(
            _is_accuracy(metric) and _score_field(entry, metric) == field
            for metric in entry.metrics.values()
        )
    )


def _is_accuracy(metric: EvalMetric) -> bool:
    """`accuracy()`, alone or wrapped by `aggregate()` or `grouped()`."""
    return _computed_metric(metric) == "accuracy"


def _warn_missing_fields(
    missing: Counter[str], results: list[Result], log: str
) -> None:
    for result in results:
        if missing[result.id]:
            logger.warning(
                f"EEE result '{result.id}' of log {log} gets no instance row for "
                f"{missing[result.id]} samples: their dict-valued score has no "
                f"field '{result.field}'. A row reads the key that the result's "
                "aggregate() metric records, else the entry name."
            )


def instance_rows(
    sample: EvalSample,
    results: list[Result],
    evaluation_id: str,
    model_id: str,
    task: str,
) -> list[eee_rows.InstanceLevelEvaluationLog]:
    """A sample's rows: one per given result that has a usable score."""
    assistant = [m for m in sample.messages if isinstance(m, ChatMessageAssistant)]
    interaction = (
        eee_rows.InteractionType.agentic
        if any(m.tool_calls for m in assistant)
        else eee_rows.InteractionType.multi_turn
        if len(assistant) > 1
        else eee_rows.InteractionType.single_turn
    )
    single_turn = interaction == eee_rows.InteractionType.single_turn
    sample_input = eee_rows.Input(
        raw=sample.input
        if isinstance(sample.input, str)
        else "\n\n".join(m.text for m in sample.input),
        reference=[sample.target] if isinstance(sample.target, str) else sample.target,
        choices=sample.choices,
    )
    output = (
        eee_rows.Output(
            raw=[sample.output.completion],
            reasoning_trace=_reasoning_list(sample.output.message)
            if sample.output.choices
            else None,
        )
        if single_turn
        else None
    )
    messages = None if single_turn else _messages(sample.messages)
    metadata = {key: json_string(value) for key, value in sample.metadata.items()}
    metadata["epoch"] = str(sample.epoch)

    rows: list[eee_rows.InstanceLevelEvaluationLog] = []
    for result in results:
        score = (sample.scores or {}).get(result.entry.scorer)
        raw = _entry_value(score, result.field)
        value = score_float(raw)
        if score is None or value is None:
            continue
        rows.append(
            eee_rows.InstanceLevelEvaluationLog(
                schema_version=EEE_SCHEMA_VERSION,
                evaluation_id=evaluation_id,
                model_id=model_id,
                evaluation_name=task,
                evaluation_result_id=result.id,
                sample_id=str(sample.id),
                interaction_type=interaction,
                input=sample_input,
                output=output,
                messages=messages,
                answer_attribution=_answer_attribution(
                    score.answer, result.entry.scorer, sample, single_turn
                ),
                evaluation=eee_rows.Evaluation(
                    score=value, is_correct=_is_correct(raw, result.entry, result.field)
                ),
                error=sample.error.message if sample.error else None,
                metadata=metadata,
            )
        )
    return rows


def _reasoning_list(message: ChatMessageAssistant) -> list[str] | None:
    reasoning = readable_reasoning(message)
    return [reasoning] if reasoning else None


def _messages(messages: list[ChatMessage]) -> list[eee_rows.Message]:
    return [
        eee_rows.Message(
            turn_idx=index,
            role=message.role,
            content=message.text
            or (
                message.error.message
                if isinstance(message, ChatMessageTool) and message.error
                else ""
            ),
            reasoning_trace=readable_reasoning(message)
            if isinstance(message, ChatMessageAssistant)
            else None,
            tool_calls=[
                eee_rows.ToolCall(
                    id=call.id,
                    name=call.function,
                    arguments={k: json_string(v) for k, v in call.arguments.items()},
                )
                for call in message.tool_calls
            ]
            if isinstance(message, ChatMessageAssistant) and message.tool_calls
            else None,
            tool_call_id=[message.tool_call_id]
            if isinstance(message, ChatMessageTool) and message.tool_call_id
            else None,
        )
        for index, message in enumerate(messages)
    ]


def _answer_attribution(
    answer: str | None, scorer: str, sample: EvalSample, single_turn: bool
) -> list[eee_rows.AnswerAttributionItem]:
    if not answer:
        return []
    if single_turn:
        found = (0, "output.raw") if answer in sample.output.completion else None
    else:
        found = next(
            (
                (index, f"messages[{index}].content")
                for index, message in reversed(list(enumerate(sample.messages)))
                if isinstance(message, ChatMessageAssistant) and answer in message.text
            ),
            None,
        )
    if found is None:
        return []
    return [
        eee_rows.AnswerAttributionItem(
            turn_idx=found[0],
            source=found[1],
            extracted_value=answer,
            extraction_method=scorer,
            is_terminal=True,
        )
    ]
