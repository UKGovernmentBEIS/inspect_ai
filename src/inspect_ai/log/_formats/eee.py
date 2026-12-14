"""Every Eval Ever (EEE) 0.3.0 files from an eval log."""

import hashlib
import math
import re
import tempfile
import time
import uuid
from datetime import datetime
from logging import getLogger
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field

from inspect_ai._util._async import run_coroutine
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai.log._log import EvalLog, EvalSample, EvalScore
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
)
from inspect_ai.scorer._metric import Score, Value

from . import _eee_instance_types as eee_rows
from . import _eee_types as eee
from ._common import (
    check_writable,
    finite,
    json_string,
    open_log_samples,
    resolve_output_dir,
    write_file,
    write_file_streaming,
)
from ._reasoning import readable_reasoning

logger = getLogger(__name__)

EEE_SCHEMA_VERSION = "0.3.0"

EEEEvaluatorRelationship = Literal[
    "first_party", "third_party", "collaborative", "other"
]
"""Relationship of the organization that ran an evaluation to the model developer."""


class EEEOptions(BaseModel):
    """Options for the `eee` (Every Eval Ever) conversion target."""

    organization_name: str
    """Who ran the evaluation. Required."""

    evaluator_relationship: EEEEvaluatorRelationship
    """Their relationship to the model developer. Required."""

    instances: bool = True
    """Write instance-level rows (`<uuid>_samples.jsonl`)."""

    model_developer: str | None = None
    """Developer of the evaluated model (e.g. "Anthropic"), for a flat model name under a hosting or local provider."""

    lower_is_better: list[str] = Field(default_factory=list)
    """`evaluation_result_id` values of metrics for which a lower value is better.

    Inspect metrics carry no direction, and EEE requires one: other metrics are
    recorded as higher-is-better, except built-in ones with a fixed direction.
    """


class EEEFiles(NamedTuple):
    """Files written by `write_eee()`."""

    aggregate: str
    """Aggregate file (`<uuid>.json`)."""

    instances: str | None
    """Instance-level rows (`<uuid>_samples.jsonl`), if any were written."""


def write_eee(
    log: str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool = False,
) -> EEEFiles:
    """Write Every Eval Ever files for a log file, in the EEE datastore layout.

    Writes `data/<task>/<developer>/<model>/<uuid>.json` and, when the log gives
    instance rows, `<uuid>_samples.jsonl` beside it, under `output_dir`.

    Args:
        log: Log file to convert. It must have `success` status and results, and not be invalidated.
        output_dir: Root of an EEE datastore checkout (local path or fsspec URL).
        options: Provenance and other EEE options.
        overwrite: Replace files that exist (by default an existing file raises).

    Returns:
        The files written.
    """
    return run_coroutine(write_eee_async(log, output_dir, options, overwrite))


async def write_eee_async(
    log: str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool = False,
) -> EEEFiles:
    """`write_eee()` for use on an event loop."""
    output_dir = resolve_output_dir(output_dir)
    async with open_log_samples(log) as log_samples:
        header = log_samples.header
        check_eee_status(header, log)
        model = model_identity(header.eval.model, options.model_developer)
        task = registry_unqualified_name(header.eval.task)
        evaluation_id = f"{task}/{model.id.replace('/', '_')}/{header.eval.eval_id}"
        file_uuid = _file_uuid(header.eval.eval_id)
        repo_dir = "/".join(
            ["data", _flatten(task, "task name"), *datastore_model_dir(model)]
        )
        aggregate_path = f"{output_dir}/{repo_dir}/{file_uuid}.json"
        samples_repo_path = f"{repo_dir}/{file_uuid}_samples.jsonl"
        samples_path = f"{output_dir}/{samples_repo_path}"

        results = evaluation_results(header, task, options)

        async with AsyncFilesystem() as fs:
            await check_writable(fs, [aggregate_path, samples_path], overwrite)

            detailed: eee.DetailedEvaluationResults | None = None
            if options.instances:
                with tempfile.TemporaryFile() as rows_file:
                    hasher = hashlib.sha256()
                    rows, skipped = 0, 0
                    binary = _binary_entries(
                        [s.scores for s in log_samples.summaries], results
                    )
                    async for sample in log_samples.samples():
                        for row in instance_rows(
                            sample, results, binary, evaluation_id, model.id, task
                        ):
                            if row is None:
                                skipped += 1
                                continue
                            line = (
                                row.model_dump_json(exclude_none=True) + "\n"
                            ).encode()
                            hasher.update(line)
                            rows_file.write(line)
                            rows += 1
                    if rows > 0:
                        await write_file_streaming(fs, samples_path, rows_file)
                        detailed = eee.DetailedEvaluationResults(
                            format=eee.Format.jsonl,
                            file_path=samples_repo_path,
                            hash_algorithm=eee.HashAlgorithm.sha256,
                            checksum=hasher.hexdigest(),
                            total_rows=rows,
                            additional_details={"skipped_rows": str(skipped)},
                        )
            if detailed is None:
                if options.instances:
                    logger.warning(
                        f"No EEE instance rows for log {log}: writing the aggregate only."
                    )
                if await fs.exists(samples_path):
                    raise FileExistsError(
                        f"Samples file {samples_path} exists, and this conversion writes "
                        "no samples file to replace it. Remove it before converting."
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
            await write_file(
                fs,
                aggregate_path,
                aggregate.model_dump_json(exclude_none=True, indent=2).encode(),
            )

    return EEEFiles(aggregate_path, samples_path if detailed else None)


def check_eee_status(header: EvalLog, log: str) -> None:
    """Raise unless the log is a `success` log with results that is not invalidated."""
    if header.status != "success" or header.results is None or header.invalidated:
        state = "invalidated" if header.invalidated else f"status '{header.status}'"
        if header.status == "success" and header.results is None:
            state = "no results"
        raise ValueError(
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
    if provider == "openai-api":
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

    @property
    def id(self) -> str:
        assert self.result.evaluation_result_id is not None
        return self.result.evaluation_result_id


def evaluation_results(header: EvalLog, task: str, options: EEEOptions) -> list[Result]:
    """One EEE result per metric of each `results.scores` entry."""
    assert header.results is not None
    dataset = header.eval.dataset
    source_data = eee.SourceDataPrivate(
        dataset_name=dataset.name or task,
        source_type="other",
        additional_details={"location": dataset.location} if dataset.location else None,
    )
    results: list[Result] = []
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
        uncertainty = _uncertainty(metrics) if primary else None
        for key, metric in entry.metrics.items():
            if primary and metric.group is None and metric.name in _UNCERTAINTY_METRICS:
                continue
            result_id = "/".join(
                [entry.scorer]
                + ([entry.name] if entry.name != entry.scorer else [])
                + ([entry.reducer] if entry.reducer else [])
                + [key]
            )
            if any(r.id == result_id for r in results):
                raise ValueError(f"Duplicate EEE evaluation_result_id '{result_id}'.")
            value = finite(metric.value)
            if value is None:
                logger.warning(
                    f"Metric '{result_id}' has value {metric.value}, which EEE "
                    "cannot represent: it gives no EEE result."
                )
                continue
            results.append(
                Result(
                    eee.EvaluationResult(
                        evaluation_result_id=result_id,
                        evaluation_name=task,
                        source_data=source_data,
                        metric_config=eee.MetricConfig(
                            metric_name=metric.name,
                            lower_is_better=result_id in options.lower_is_better
                            or metric.name in _LOWER_IS_BETTER,
                        ),
                        score_details=eee.ScoreDetails(
                            score=value,
                            uncertainty=uncertainty if key == primary else None,
                        ),
                    ),
                    entry,
                )
            )
    return results


def _uncertainty(metrics: dict[str, Any]) -> eee.Uncertainty | None:
    def value(name: str) -> float | None:
        return next((finite(m.value) for m in metrics.values() if m.name == name), None)

    stderr, bootstrap, std = value("stderr"), value("bootstrap_stderr"), value("std")
    standard_error = (
        eee.StandardError(value=stderr, method="analytic")
        if stderr is not None
        else eee.StandardError(value=bootstrap, method="bootstrap")
        if bootstrap is not None
        else None
    )
    if standard_error is None and std is None:
        return None
    return eee.Uncertainty(standard_error=standard_error, standard_deviation=std)


# Instance rows ----------------------------------------------------------------

_LETTER_VALUES = {"C": 1.0, "I": 0.0, "P": 0.5, "N": 0.0}


def _entry_value(score: Score | None, entry: EvalScore) -> Value | None:
    """The raw value of `entry` in a sample's score for its scorer."""
    if score is None:
        return None
    if isinstance(score.value, dict):
        return score.value.get(entry.name) if entry.name != entry.scorer else None
    return score.value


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


def _binary_entries(
    sample_scores: list[dict[str, Score] | None], results: list[Result]
) -> set[str]:
    """Ids of the results whose entry's score values are all 0 or 1."""
    binary: set[str] = set()
    for result in results:
        values = [
            score_float(
                _entry_value((scores or {}).get(result.entry.scorer), result.entry)
            )
            for scores in sample_scores
        ]
        if all(v in (0.0, 1.0) for v in values if v is not None):
            binary.add(result.id)
    return binary


def _is_correct(value: Value | None, binary: bool) -> bool:
    if value == "C" or value is True:
        return True
    return (
        binary
        and isinstance(value, int | float)
        and not isinstance(value, bool)
        and value == 1
    )


def instance_rows(
    sample: EvalSample,
    results: list[Result],
    binary: set[str],
    evaluation_id: str,
    model_id: str,
    task: str,
) -> list[eee_rows.InstanceLevelEvaluationLog | None]:
    """A sample's rows, one per evaluation result (None for a row that is skipped)."""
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

    rows: list[eee_rows.InstanceLevelEvaluationLog | None] = []
    for result in results:
        score = (sample.scores or {}).get(result.entry.scorer)
        raw = _entry_value(score, result.entry)
        value = score_float(raw)
        if score is None or value is None:
            rows.append(None)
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
                    score=value, is_correct=_is_correct(raw, result.id in binary)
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
            content=message.text,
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
