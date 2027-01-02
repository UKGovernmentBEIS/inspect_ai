import json
import logging
import math
import numbers
import sys
from typing import Any, Iterable, NamedTuple, cast

from pydantic import TypeAdapter, ValidationError

from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.util._checkpoint._triggers import CheckpointTrigger
from inspect_ai.util._checkpoint.config import CheckpointSampleConfig
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec

from ._dataset import (
    Dataset,
    DatasetRecord,
    FieldSpec,
    RecordToSample,
    Sample,
)

logger = logging.getLogger(__name__)


def normalise_sample_id(id: str | int | None) -> str:
    if isinstance(id, str) and id.isdigit():
        id = int(id)
    return id if isinstance(id, str) else str(id).zfill(20)


SampleIdEpoch = tuple[str | int, int]
"""A sample's dataset-typed ``(id, epoch)``."""


# determine how we will go from file records to samples. if there is
# no field spec, we assume the column names "input" and "target",
# otherwise use the provided field spec or custom converter function
def record_to_sample_fn(
    sample_fields: FieldSpec | RecordToSample | None,
) -> RecordToSample:
    if sample_fields is None:
        sample_fields = FieldSpec()

    if isinstance(sample_fields, FieldSpec):
        # fields that are only read when the field spec names them
        opt_in_fields = {
            name: getattr(sample_fields, name) for name in ("sandbox", "files", "setup")
        }
        warned = False

        def warn_unmapped_sandbox_fields(record: DatasetRecord) -> None:
            # warn (once per dataset) about fields that would have been read
            # by default in earlier versions and are now ignored
            nonlocal warned
            if warned:
                return
            mapped = set(opt_in_fields.values())
            unmapped = [
                name
                for name, field_name in opt_in_fields.items()
                if field_name is None
                and name not in mapped
                and not is_none_or_nan(record.get(name))
                and record.get(name) != ""
            ]
            if unmapped:
                warned = True
                names = ", ".join(f"'{name}'" for name in unmapped)
                spec = ", ".join(f'{name}="{name}"' for name in unmapped)
                logger.warning(
                    f"Dataset records have {names} field(s) that are not being "
                    "read. Sample sandbox, files, and setup are no longer read "
                    "from datasets by default (they can run code and read files "
                    "on the host). If you trust this dataset, read them with "
                    f"sample_fields=FieldSpec({spec})."
                )

        warned_target = False

        def warn_missing_target_field(record: DatasetRecord) -> None:
            # warn (once per dataset) when the field spec names a target field
            # that isn't there. Targets are optional, so a record without the
            # default field is not a mistake.
            nonlocal warned_target
            if (
                not warned_target
                and sample_fields.target != FieldSpec.target
                and sample_fields.target not in record
            ):
                warned_target = True
                logger.warning(
                    f"A dataset record has no '{sample_fields.target}' field to read the "
                    "target from, so its sample has a blank target."
                )

        def record_to_sample(record: DatasetRecord) -> Sample:
            # collect metadata if specified
            metadata: dict[str, Any] | None = None
            if sample_fields.metadata:
                if isinstance(sample_fields.metadata, list):
                    metadata = {}
                    for name in sample_fields.metadata:
                        metadata[name] = record.get(name)
                else:
                    # must be frozen
                    if not sample_fields.metadata.model_config.get("frozen", False):
                        raise ValueError(
                            f"Metadata model {sample_fields.metadata.__name__} must have frozen=True"
                        )

                    # filter to only fields in the model
                    model_fields = record.get("metadata", None)
                    if isinstance(model_fields, str):
                        model_fields = json.loads(model_fields)
                    elif model_fields is None:
                        model_fields = {
                            k: v
                            for k, v in record.items()
                            if k in sample_fields.metadata.__pydantic_fields__.keys()
                        }

                    # parse and return metadata
                    try:
                        metadata = sample_fields.metadata(**model_fields).model_dump()
                    except ValidationError as ex:
                        raise ValueError(
                            f"Could not parse metadata into {sample_fields.metadata.__name__}: {ex}"
                        )
            elif "metadata" in record:
                metadata_field = record.get("metadata")
                if is_none_or_nan(metadata_field):
                    metadata = None
                elif isinstance(metadata_field, str):
                    metadata = json.loads(metadata_field)
                elif isinstance(metadata_field, dict):
                    metadata = metadata_field
                else:
                    raise ValueError(
                        f"Unexpected type for 'metadata' field: {type(metadata_field)}"
                    )

            sample_id = record.get(sample_fields.id, None)
            try:
                choices = read_choices(record.get(sample_fields.choices))
            except ValueError as ex:
                if sample_id is None:
                    raise
                raise ValueError(f"Sample {sample_id!r}: {ex}") from ex

            # sandbox, files, and setup are only read when the field spec names
            # them (they can run code and read host files, so a dataset can't
            # provide them unless the task author opts in)
            warn_unmapped_sandbox_fields(record)
            warn_missing_target_field(record)

            # return sample
            return Sample(
                input=read_input(record.get(sample_fields.input)),
                target=read_target(record.get(sample_fields.target)),
                choices=choices,
                id=sample_id,
                description=read_description(record.get(sample_fields.description))
                if sample_fields.description is not None
                else None,
                metadata=metadata,
                sandbox=read_sandbox(record.get(sample_fields.sandbox))
                if sample_fields.sandbox is not None
                else None,
                files=read_files(record.get(sample_fields.files))
                if sample_fields.files is not None
                else None,
                setup=read_setup(record.get(sample_fields.setup))
                if sample_fields.setup is not None
                else None,
                checkpoint=read_checkpoint(record.get(sample_fields.checkpoint))
                if sample_fields.checkpoint is not None
                else None,
            )

        return record_to_sample

    else:
        return sample_fields


def data_to_samples(
    data: Iterable[DatasetRecord], data_to_sample: RecordToSample, auto_id: bool
) -> list[Sample]:
    next_id = 1
    samples: list[Sample] = []
    for record in data:
        record_samples = as_sample_list(data_to_sample(record))
        if auto_id:
            for record_sample in record_samples:
                record_sample.id = next_id
                next_id += 1
        samples.extend(record_samples)
    return samples


def as_sample_list(samples: Sample | list[Sample]) -> list[Sample]:
    if isinstance(samples, list):
        return samples
    else:
        return [samples]


def is_none_or_nan(obj: Any) -> bool:
    return obj is None or (isinstance(obj, float) and math.isnan(obj))


def read_input(input: Any | None) -> str | list[ChatMessage]:
    if is_none_or_nan(input) or not input:
        raise ValueError("No input in dataset")
    if not isinstance(input, str):
        return read_messages(input)
    else:
        return input


def read_messages(messages: list[dict[str, Any]]) -> list[ChatMessage]:
    chat_messages: list[ChatMessage] = []
    for message in messages:
        role = message.get("role", None)

        content = message.get("content", None)
        if content is None:
            raise ValueError("content not specified for chat input in dataset")

        metadata = message.get("metadata")
        match role:
            case "system":
                chat_messages.append(
                    ChatMessageSystem(
                        content=content, source="input", metadata=metadata
                    )
                )
            case "user":
                chat_messages.append(
                    ChatMessageUser(content=content, source="input", metadata=metadata)
                )
            case "assistant":
                chat_messages.append(
                    ChatMessageAssistant(
                        content=content,
                        source="input",
                        metadata=metadata,
                        tool_calls=message.get("tool_calls", None),
                    )
                )
            case "tool":
                chat_messages.append(
                    ChatMessageTool(
                        content=content,
                        source="input",
                        metadata=metadata,
                        tool_call_id=message.get("tool_call_id", None),
                        function=message.get("function", None),
                        error=message.get("error", None),
                    )
                )
            case _:
                raise ValueError("role not specified for chat input in dataset")

    return chat_messages


def read_target(obj: Any | None) -> str | list[str]:
    # treat float NaN (commonly produced by HuggingFace / pandas for missing
    # string values) the same as None rather than stringifying it to "nan"
    if is_none_or_nan(obj):
        return ""
    return [str(item) for item in obj] if isinstance(obj, list) else str(obj)


def read_choices(obj: Any | None) -> list[str] | None:
    """Read answer choices from a dataset field.

    Trailing empty or whitespace-only choices are removed. A blank that
    remains before a later option is rejected, because dropping it would
    renumber the remaining answers while the target stays as written.
    Text from a string field is stripped. A string with no comma is split
    on whitespace.

    Args:
        obj: Choices as a list, a comma-separated string, or another value
            stringified into a single choice. None and NaN mean the field
            is absent.

    Returns:
        The choices, or None when the field is absent.

    Raises:
        ValueError: If a blank choice sits before a later option.
    """
    if is_none_or_nan(obj):
        return None
    if isinstance(obj, list):
        return _drop_trailing_blank_choices([str(choice) for choice in obj], obj)
    if isinstance(obj, str):
        choices = obj.split(",")
        if len(choices) == 1:
            choices = obj.split()
        return [choice.strip() for choice in _drop_trailing_blank_choices(choices, obj)]
    return [str(obj)]


def _drop_trailing_blank_choices(choices: list[str], source: object) -> list[str]:
    """Remove trailing blank choices without shifting later answer letters.

    Args:
        choices: Choice strings, not yet stripped.
        source: The field value as read, quoted in the error.

    Returns:
        Choices with a trailing run of blanks removed.

    Raises:
        ValueError: If a blank choice sits before a later option.
    """
    end = len(choices)
    while end > 0 and not choices[end - 1].strip():
        end -= 1
    kept = choices[:end]
    if any(not choice.strip() for choice in kept):
        raise ValueError(
            f"Choices {source!r} contain a blank before a later option. "
            "Removing it would change answer labels; correct the choices and target, "
            "or use a custom sample_fields function to keep the blank."
        )
    return kept


def read_description(description: Any | None) -> str | None:
    if is_none_or_nan(description):
        return None
    if not isinstance(description, str):
        raise ValueError(
            f"Sample 'description' field must be a string (got {type(description).__name__})"
        )
    # empty CSV cells read as "" (no description)
    return description or None


def read_setup(setup: Any | None) -> str | None:
    if not is_none_or_nan(setup):
        return str(setup)
    else:
        return None


def read_sandbox(sandbox: Any | None) -> SandboxEnvironmentSpec | None:
    if not is_none_or_nan(sandbox):
        if isinstance(sandbox, str):
            if sandbox.strip().startswith("["):
                sandbox = json.loads(sandbox)
            else:
                return SandboxEnvironmentSpec(sandbox)

        if isinstance(sandbox, list):
            if len(sandbox) == 2:
                return SandboxEnvironmentSpec(str(sandbox[0]), str(sandbox[1]))
            else:
                raise ValueError(
                    f"Invalid 'sandbox' value: '{str(sandbox)}'. Sandbox must be string or 2-item list"
                )

        # didn't find the right type
        raise ValueError(f"Unexpected type for 'sandbox' field: {type(sandbox)}")
    else:
        return None


def read_files(files: Any | None) -> dict[str, str] | None:
    if not is_none_or_nan(files):
        if isinstance(files, str):
            files = json.loads(files)
        if isinstance(files, dict):
            if all(isinstance(v, str) for v in files.values()):
                return cast(dict[str, str], files)

        # didn't find the right type
        raise ValueError(f"Unexpected type for 'files' field: {type(files)}")
    else:
        return None


_CHECKPOINT_ADAPTER: TypeAdapter[CheckpointSampleConfig | None] = TypeAdapter(
    CheckpointSampleConfig | None
)


def read_checkpoint(checkpoint: Any | None) -> CheckpointSampleConfig | None:
    """Parse a serialized sample ``checkpoint`` configuration.

    Validates through the same pydantic contract as :class:`Sample`'s
    ``checkpoint`` field, so explicit zero and empty overrides survive.
    Missing values (``None``, NaN, a blank CSV cell, or the JSON ``null``
    literal) map to ``None``; other strings are JSON-decoded first, so a CSV
    or Hugging Face cell holding a JSON object works like an object in
    JSON/JSONL.

    A dataset record cannot set ``trigger`` (unless it is already a trigger
    object): turn, token and cost interval triggers all serialize as
    ``{"every": N}``, so a serialized trigger cannot be trusted, and a sample
    trigger overrides the task's. A missing or null ``trigger`` inherits the
    task or eval trigger (or the default).
    """
    if is_none_or_nan(checkpoint):
        return None

    if isinstance(checkpoint, str):
        if not checkpoint.strip():
            return None
        try:
            checkpoint = json.loads(checkpoint)
        except ValueError as ex:
            raise _checkpoint_parse_error(ex) from ex

    trigger = checkpoint.get("trigger") if isinstance(checkpoint, dict) else None
    if trigger is not None and not isinstance(trigger, CheckpointTrigger):
        raise ValueError(
            "A dataset record cannot set the checkpoint 'trigger'. Turn, token and "
            'cost interval triggers all serialize as {"every": N}, so a trigger '
            "read from a dataset cannot be trusted to keep its kind. Remove "
            "'trigger' to inherit the task or eval trigger (or the default). To "
            "choose a trigger, set it with Task(checkpoint=CheckpointConfig("
            "trigger=...)) or eval(checkpoint=...), or construct it in a custom "
            "sample_fields "
            f"converter. Got: {trigger!r}"
        )

    try:
        return _CHECKPOINT_ADAPTER.validate_python(checkpoint)
    except ValueError as ex:
        raise _checkpoint_parse_error(ex) from ex


def _checkpoint_parse_error(ex: ValueError) -> ValueError:
    return ValueError(
        "Could not parse 'checkpoint' field as a sample checkpoint configuration. "
        "If this column contains other data, use FieldSpec(checkpoint=None) to "
        'ignore it, FieldSpec(checkpoint="<column>") to read another column, or a '
        f"custom sample_fields converter. Details: {ex}"
    )


def shuffle_choices_if_requested(
    dataset: Dataset, shuffle_choices: bool | int | None
) -> None:
    """
    Shuffle the choices in the dataset if requested.

    The `shuffle_choices` parameter passed to `json_dataset`, `csv_dataset`,
    and `hf_dataset` can be a boolean, an integer, or `None` (default).
    If it is a boolean, it will shuffle the choices if the value is `True`,
    and do nothing if it is `False`.
    If it is an integer, it will shuffle the choices using the integer as the seed.
    """
    # Note that `isinstance(x, int)` returns True if x is True or False,
    # so we need to check for both explicitly
    if shuffle_choices is True:
        dataset.shuffle_choices()
    elif shuffle_choices is False:
        pass
    elif isinstance(shuffle_choices, int):
        dataset.shuffle_choices(seed=shuffle_choices)


class ResolvedShuffle(NamedTuple):
    """Shuffle settings for a dataset loader.

    `seed` is None for an unseeded shuffle and is ignored when `enabled` is False.
    """

    enabled: bool
    seed: int | None


def resolve_shuffle(shuffle: bool | int | None, seed: int | None) -> ResolvedShuffle:
    """Resolve the `shuffle` and `seed` arguments passed to a dataset loader.

    A boolean `shuffle` uses `seed` as given, and None means no shuffle. An
    integer `shuffle` (including 0) is itself the seed, so passing a non-None
    `seed` with it is an error. `bool` is a subclass of `int`, so booleans are
    checked first. numpy booleans and integers are accepted the same way.

    Raises:
        TypeError: If `shuffle` is not a bool, int or None.
        ValueError: If `shuffle` is a negative integer, or an integer passed
            with a non-None `seed`.
    """
    if shuffle is None:
        return ResolvedShuffle(enabled=False, seed=seed)
    if isinstance(shuffle, bool) or _is_numpy_bool(shuffle):
        return ResolvedShuffle(enabled=bool(shuffle), seed=seed)
    if not isinstance(shuffle, numbers.Integral):
        raise TypeError(
            f"shuffle must be a bool or an int seed, got {type(shuffle).__name__}."
        )
    shuffle_seed = int(shuffle)
    if shuffle_seed < 0:
        raise ValueError(f"shuffle seed must be non-negative, got {shuffle_seed}.")
    if seed is not None:
        raise ValueError(
            f"Pass either an integer shuffle seed (shuffle={shuffle_seed}) or seed={seed}, not both."
        )
    return ResolvedShuffle(enabled=True, seed=shuffle_seed)


def _is_numpy_bool(value: object) -> bool:
    # a numpy bool can only exist if numpy is already imported, so check
    # sys.modules rather than importing numpy here
    numpy = sys.modules.get("numpy")
    return numpy is not None and isinstance(value, numpy.bool_)
