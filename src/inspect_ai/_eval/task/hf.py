import inspect
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from string import Formatter, ascii_uppercase
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from pydantic_core import PydanticCustomError
from rich.markup import escape

from inspect_ai._eval.task import Task
from inspect_ai._eval.task.epochs import Epochs
from inspect_ai._eval.task.util import split_spec
from inspect_ai._util.content import ContentImage, ContentText
from inspect_ai._util.error import PrerequisiteError, pip_dependency_error
from inspect_ai._util.logger import warn_once
from inspect_ai._util.registry import (
    DisallowedRegistryArg,
    create_registry_object,
    registry_info,
    registry_lookup,
    set_registry_info,
)
from inspect_ai._util.rich import escape_control_characters
from inspect_ai._util.version import verify_required_version
from inspect_ai.dataset import Dataset, FieldSpec, Sample, hf_dataset
from inspect_ai.dataset._dataset import DatasetRecord
from inspect_ai.dataset._sources.util import check_sample_input_media
from inspect_ai.dataset._util import read_description
from inspect_ai.model import ChatMessageUser, ModelRole
from inspect_ai.scorer._scorer import Scorer
from inspect_ai.solver._solver import Solver
from inspect_ai.util._resource import literal_resources

if TYPE_CHECKING:
    from inspect_ai.model import ChatMessage

logger = getLogger(__name__)


class HFSolver(BaseModel):
    name: Literal[
        "prompt_template",
        "system_message",
        "user_message",
        "chain_of_thought",
        "use_tools",
        "generate",
        "self_critique",
        "multiple_choice",
    ]
    args: Any = Field(default_factory=dict)
    """Checked when the solver is created from the task."""


class HFScorer(BaseModel):
    name: Literal[
        "includes",
        "match",
        "pattern",
        "answer",
        "exact",
        "f1",
        "model_graded_qa",
        "model_graded_fact",
        "choice",
        "math",
    ]
    args: Any = Field(default_factory=dict)
    """Checked when the scorer is created from the task."""


def _plain_fields(template: str) -> str:
    """Check that every replacement field in `template` is a plain name.

    Fields nested in a format spec (`{x:{width}}`) are checked too; a format
    spec nested in such a field can be static text but cannot hold another
    field. Conversions (`!r`) and format specs are allowed; attribute and
    index steps (`{x.y}`, `{x[0]}`) are not. Only the template's syntax is
    checked: field lookup and conversion still happen during formatting.

    Raises:
        PydanticCustomError: `template` cannot be parsed, a replacement
            field in it has an attribute or index step, or fields are nested
            more than one level deep.
    """
    _check_fields(template, depth=0)
    return template


def _check_fields(template: str, depth: int) -> None:
    try:
        fields = list(Formatter().parse(template))
    except ValueError as ex:
        raise PydanticCustomError(
            "template_syntax", "it is not a valid template: {error}", {"error": ex}
        ) from None
    for _, name, spec, _ in fields:
        if name is None:
            continue
        field = "{" + name + "}"
        if depth > 1:
            raise PydanticCustomError(
                "template_nesting",
                "replacement field '{field}' is nested in format specs more "
                "than one level deep",
                {"field": field},
            )
        if "." in name or "[" in name:
            raise PydanticCustomError(
                "template_field",
                "replacement field '{field}' has an attribute or index step "
                "(eval.yaml templates can only use plain field names)",
                {"field": field},
            )
        if spec:
            _check_fields(spec, depth + 1)


HFTemplate = Annotated[str, AfterValidator(_plain_fields)]
"""A template argument in an `eval.yaml`: a string whose fields are plain names."""

HF_SOLVER_ARGS: dict[str, dict[str, Any]] = {
    "prompt_template": {"template": HFTemplate},
    "system_message": {"template": HFTemplate},
    "user_message": {"template": HFTemplate},
    "chain_of_thought": {"template": HFTemplate},
    "use_tools": {},
    "generate": {
        "max_tokens": int,
        "temperature": FiniteFloat,
        "top_p": FiniteFloat,
        "top_k": int,
        "seed": int,
        "stop_seqs": list[str],
        "frequency_penalty": FiniteFloat,
        "presence_penalty": FiniteFloat,
    },
    "self_critique": {
        "critique_template": HFTemplate,
        "completion_template": HFTemplate,
    },
    "multiple_choice": {
        "template": HFTemplate,
        "cot": bool,
        "multiple_correct": bool,
        "max_tokens": int,
    },
}
"""Arguments an `eval.yaml` may pass to each solver, with their types."""

_MODEL_GRADED_ARGS: dict[str, Any] = {
    "template": HFTemplate,
    "instructions": str,
    "grade_pattern": str,
    "include_history": bool,
    "partial_credit": bool,
}

HF_SCORER_ARGS: dict[str, dict[str, Any]] = {
    "includes": {"ignore_case": bool},
    "match": {
        "location": Literal["begin", "end", "any", "exact"],
        "ignore_case": bool,
        "numeric": bool,
    },
    "pattern": {"pattern": str, "ignore_case": bool, "match_all": bool},
    "answer": {"pattern": Literal["letter", "word", "line"]},
    "exact": {},
    "f1": {"stop_words": list[str]},
    "model_graded_qa": _MODEL_GRADED_ARGS,
    "model_graded_fact": _MODEL_GRADED_ARGS,
    "choice": {},
    "math": {},
}
"""Arguments an `eval.yaml` may pass to each scorer, with their types."""

HF_SCORER_METADATA = "inspect_ai/eval_yaml"
"""Registry metadata key that marks a scorer built from an `eval.yaml` (value `True`)."""


@dataclass
class HFFieldSpec(FieldSpec):
    choices: str | list[str] | None = field(default=None)  # type: ignore[assignment]
    """ Overriding the FieldSpec to fit field spec coming from the eval.yaml """
    input_image: str | None = field(default=None)
    """ Optional field name for image data (data URI) to combine with text input for multimodal tasks """


HFEpochReducer = Annotated[
    str,
    StringConstraints(pattern=r"^(pass_at_\d+|at_least_\d+|max|mode|median|mean)$"),
]


class HFTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None)
    config: str = Field(default="default")
    split: str = Field(default="test")
    field_spec: HFFieldSpec
    shuffle_choices: bool | None = Field(default=None)
    epochs: int = Field(default=1, ge=1)
    epoch_reducer: HFEpochReducer | None = Field(default=None)
    solvers: list[HFSolver] = Field(min_length=1)
    scorers: list[HFScorer] = Field(min_length=1)


MAX_EVAL_YAML_BYTES = 1024 * 1024
"""Largest `eval.yaml` that will be read."""


class _NoAliasLoader(yaml.SafeLoader):
    """Safe YAML loader that refuses aliases (`*name`)."""

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise PrerequisiteError("YAML aliases are not supported in eval.yaml.")
        return super().compose_node(parent, index)


def _load_eval_yaml(path: Path) -> dict[str, Any]:
    """Read a Hub-delivered eval.yaml as UTF-8.

    YAML is UTF-8 by spec, but ``open`` defaults to the locale encoding,
    which crashes or silently corrupts non-ASCII task configs on Windows
    (cp1252) and under the C locale (#5597).

    Files larger than `MAX_EVAL_YAML_BYTES` and YAML aliases are refused.
    """
    with open(path, "rb") as f:
        content = f.read(MAX_EVAL_YAML_BYTES + 1)
    if len(content) > MAX_EVAL_YAML_BYTES:
        raise PrerequisiteError(
            f"eval.yaml file at {path} is larger than the "
            f"{MAX_EVAL_YAML_BYTES} byte limit."
        )
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as ex:
        raise PrerequisiteError(
            f"eval.yaml file at {path} is not valid UTF-8: {ex}"
        ) from ex
    return cast(dict[str, Any], yaml.load(text, Loader=_NoAliasLoader))


def _valid_unicode(text: str) -> bool:
    """Whether `text` has no unpaired surrogates, so it round-trips through a log."""
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _printable(text: str) -> str:
    """`text` on one line, with unpaired surrogates shown as escapes."""
    text = text.encode("utf-8", "backslashreplace").decode("utf-8")
    text = text.translate({0x2028: "\\u2028", 0x2029: "\\u2029"})
    return escape_control_characters(text)


def _spec_error(message: str) -> PrerequisiteError:
    """An error that shows Hub-supplied text as written, on one line.

    The CLI prints a `PrerequisiteError` message as Rich markup, so markup in
    `message` is escaped.
    """
    return PrerequisiteError(escape(_printable(message)))


def _hf_spec_args(
    task_name: str,
    kind: Literal["solver", "scorer"],
    name: str,
    args: dict[Any, Any],
    schema: dict[str, Any],
) -> None:
    """Check `eval.yaml` arguments for a solver or scorer against its schema.

    Raises:
        PrerequisiteError: An argument name is not a string, an argument is
            not in the schema, its value does not have the schema's type, or
            a string in it is not valid Unicode (an unpaired surrogate from a
            YAML escape). A template's replacement fields must be plain
            names (see `HFTemplate`).
    """
    for arg, value in args.items():
        if not isinstance(arg, str):
            raise _spec_error(
                f"Task '{task_name}' {kind} '{name}' has an argument name "
                "that is not a string."
            )
        context = f"Task '{task_name}' {kind} '{name}' argument '{arg}'"
        if arg not in schema:
            supported = ", ".join(f"'{a}'" for a in schema) or "none"
            raise _spec_error(
                f"{context} is not supported in eval.yaml "
                f"(supported arguments: {supported})."
            )
        for text in value if isinstance(value, list) else [value]:
            if isinstance(text, str) and not _valid_unicode(text):
                raise _spec_error(
                    f"{context} is not a valid value: it is not valid Unicode."
                )
        try:
            TypeAdapter(schema[arg]).validate_python(value, strict=True)
        except ValidationError as ex:
            raise _spec_error(
                f"{context} is not a valid value: {ex.errors()[0]['msg']}."
            ) from None


_REQUIRED_GRADER = {"name": "grader", "required": True}
"""The `model_role` a scorer built from an `eval.yaml` records when it requires a grader."""


def _hf_grader_args(task_name: str, name: str, args: dict[Any, Any]) -> bool:
    """Whether a model-graded scorer's spec names a grader `model`.

    The eval chooses the grader, so the `model` (a model name) is dropped
    from `args` with a warning and the scorer then requires the eval's
    `grader` model role.

    Raises:
        PrerequisiteError: The `model` is not a valid Unicode string.
    """
    if name.startswith("model_graded") and "model" in args:
        context = f"Task '{task_name}' scorer '{name}' argument 'model'"
        if not isinstance(args["model"], str):
            raise _spec_error(
                f"{context} is not a valid value: Input should be a valid string."
            )
        if not _valid_unicode(args["model"]):
            raise _spec_error(
                f"{context} is not a valid value: it is not valid Unicode."
            )
        warn_once(
            logger,
            _printable(
                f"Task '{task_name}' scorer '{name}' argument 'model' in eval.yaml "
                "is ignored: the scorer requires a 'grader' model role "
                "(for example `--model-role grader=<model>`)."
            ),
        )
        del args["model"]
        return True
    return False


def _hf_builtin(kind: Literal["solver", "scorer"], name: str) -> object:
    """The built-in solver or scorer factory exported under `name`."""
    import inspect_ai.scorer
    import inspect_ai.solver

    return getattr(inspect_ai.solver if kind == "solver" else inspect_ai.scorer, name)


def _hf_create(
    task_name: str,
    kind: Literal["solver", "scorer"],
    name: str,
    args: dict[Any, Any],
    *,
    required_grader: bool = False,
) -> object:
    """Create a built-in solver or scorer from `eval.yaml` arguments.

    A model-graded scorer whose spec names a grader `model` (or that is
    rebuilt with `required_grader`) requires the eval's `grader` model role.

    `name` always selects the built-in factory: a same-name registration is
    not used, and a registration that replaces the built-in is refused.
    No model or registry object is built from the arguments, and template
    arguments are used as literal text, never read as a file or URL.
    Scorers are marked with `HF_SCORER_METADATA` so that rescoring a log
    rebuilds them the same way.
    """
    schema = (HF_SOLVER_ARGS if kind == "solver" else HF_SCORER_ARGS).get(name)
    if schema is None:
        raise _spec_error(
            f"Task '{task_name}' {kind} '{name}' is not supported in eval.yaml."
        )
    factory = _hf_builtin(kind, name)
    qualified = registry_info(factory).name
    if registry_lookup(kind, qualified) is not factory:
        raise _spec_error(
            f"Task '{task_name}' {kind} '{name}' cannot be created from eval.yaml: "
            f"'{qualified}' is registered by code other than Inspect."
        )
    if not isinstance(args, dict):
        raise _spec_error(
            f"Task '{task_name}' {kind} '{name}' field 'args' is not a mapping."
        )
    args = dict(args)
    if kind == "scorer" and _hf_grader_args(task_name, name, args):
        required_grader = True
    _hf_spec_args(task_name, kind, name, args, schema)
    for param in inspect.signature(cast(Any, factory)).parameters.values():
        if (
            param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
            and param.default is param.empty
            and param.name not in args
        ):
            raise _spec_error(
                f"Task '{task_name}' {kind} '{name}' argument '{param.name}' "
                "is required."
            )
    if required_grader:
        if not name.startswith("model_graded"):
            raise _spec_error(
                f"Task '{task_name}' {kind} '{name}' cannot require a grader."
            )
        args["model_role"] = ModelRole("grader", required=True)
    try:
        with literal_resources():
            created = create_registry_object(
                kind, qualified, args, allowed_types=frozenset()
            )
    except DisallowedRegistryArg as ex:
        raise _spec_error(
            f"Task '{task_name}' {kind} '{name}' argument '{'.'.join(ex.path)}': "
            f"{ex.kind} cannot be created from eval.yaml."
        ) from None
    if kind == "scorer":
        info = registry_info(created)
        set_registry_info(
            created,
            info.model_copy(
                update={"metadata": info.metadata | {HF_SCORER_METADATA: True}}
            ),
        )
    return created


def hf_scorer_from_log(task_name: str, name: str, options: dict[str, Any]) -> Scorer:
    """Rebuild a scorer that a log records as built from an `eval.yaml`.

    The scorer is built as `task_create_from_hf()` built it: the built-in
    factory, the `eval.yaml` argument rules, literal templates and, when it
    recorded one, the required `grader` model role.

    Raises:
        PrerequisiteError: `name` or `options` are not allowed in eval.yaml.
    """
    options = dict(options)
    required_grader = "model_role" in options
    if required_grader:
        model_role = options.pop("model_role")
        if not (
            isinstance(model_role, dict)
            and model_role.keys() == _REQUIRED_GRADER.keys()
            and model_role["name"] == "grader"
            and model_role["required"] is True
        ):
            raise _spec_error(
                f"Task '{task_name}' scorer '{name}' argument 'model_role' "
                "is not supported in eval.yaml."
            )
    return cast(
        Scorer,
        _hf_create(task_name, "scorer", name, options, required_grader=required_grader),
    )


def task_create_from_hf(task_name: str, **kwargs: Any) -> list[Task]:
    """Build a Task from a full config definition (solvers, scorers, dataset, etc.)."""
    try:
        from huggingface_hub import errors as hf_errors
        from huggingface_hub import hf_hub_download

        verify_required_version("HuggingFace Tasks", "huggingface_hub", "1.0.0")

    except ImportError:
        raise pip_dependency_error(
            "HuggingFace Dataset Tasks (hf/)", ["huggingface_hub"]
        ) from None

    # see if there is a revision in the repo_id (otherwise use task arg)
    task_spec, spec_revision = split_spec(task_name.replace("hf/", ""))
    revision = (
        spec_revision if spec_revision is not None else kwargs.get("revision", "main")
    )

    # see if there is a name in the spec or just a repo id
    # (if there is a name we'll use it to filter the task list)
    repo_id, name = parse_task_spec(task_spec)

    # load config
    try:
        yaml_path = Path(
            hf_hub_download(
                repo_id=repo_id,
                filename="eval.yaml",
                repo_type="dataset",
                revision=revision,
            )
        )
    except hf_errors.EntryNotFoundError:
        raise PrerequisiteError(
            f"No 'eval.yaml' file found for Hugging Face Dataset '{repo_id}'"
        )

    # read tasks
    global_config = _load_eval_yaml(yaml_path)
    task_configs = global_config.get("tasks", None)
    if task_configs is None:
        raise PrerequisiteError("eval.yaml does not include 'tasks' field.")

    tasks: list[Task] = []
    for task_config in task_configs:
        # validate config
        hf_task = HFTask.model_validate(task_config)

        # if there is more than one task then 'id' is required
        if len(task_configs) > 1 and hf_task.id is None:
            raise PrerequisiteError(
                "Task 'id' field is required if there are more than 1 tasks in 'eval.yaml'"
            )

        # filter on id if specified
        if name is not None and hf_task.id != name:
            continue

        # use id disambiguator if more than 1 task
        name_for_task = (
            f"{task_name}/{hf_task.id}" if len(task_configs) > 1 else task_name
        )

        # task reference for diagnostics: repo, task id, then any revision
        label = f"hf/{repo_id}"
        if hf_task.id is not None and (name is not None or len(task_configs) > 1):
            label += f"/{hf_task.id}"
        if revision is not None and (spec_revision is not None or "revision" in kwargs):
            label += f"@{revision}"

        # Build solvers and scorers
        solvers = [
            cast(Solver, _hf_create(label, "solver", s.name, s.args))
            for s in hf_task.solvers
        ]
        scorers = [
            cast(Scorer, _hf_create(label, "scorer", s.name, s.args))
            for s in hf_task.scorers
        ]

        # create dataset
        dataset = _hf_task_dataset(repo_id, revision, hf_task)

        # shuffle choides if requested
        if hf_task.shuffle_choices:
            dataset.shuffle_choices()

        # Build and return task
        task = Task(
            name=name_for_task,
            dataset=dataset,
            solver=solvers,
            scorer=scorers,
            epochs=Epochs(hf_task.epochs, hf_task.epoch_reducer),
        )

        # Set file attributes
        tasks.append(task)

    # raise if there are no tasks
    if len(tasks) == 0:
        raise PrerequisiteError(f"No tasks matching '{task_name}' were found.")

    return tasks


def parse_task_spec(task_spec: str) -> tuple[str, str | None]:
    parts = task_spec.split("/")

    if len(parts) == 2:
        repo_id = task_spec
        taskname: str | None = None
    elif len(parts) == 3:
        repo_id = f"{parts[0]}/{parts[1]}"
        taskname = parts[2]
    else:
        raise ValueError(f"Expected 2 or 3 components, got {len(parts)}")

    return repo_id, taskname


def _sanitize_target(record: DatasetRecord, target: str, is_choices: bool) -> str:
    # if the target is a literal, return the value after the colon without checking the record.
    if target.startswith("literal:"):
        target = target.removeprefix("literal:")
        return target

    # otherwise, get the target from the record and convert to a letter if it's a number.
    target = record[target]
    if isinstance(target, int) and is_choices:
        target = ascii_uppercase[target]

    return str(target)


def _sanitize_choices(
    record: DatasetRecord, choices: str | list[str] | None
) -> Any | None:
    # if the choices are a list, return the values from the record.
    if choices is None:
        return None

    if isinstance(choices, list):
        return [record[choice] for choice in choices]
    else:
        return record[choices]


def _hf_task_dataset(repo_id: str, revision: str, hf_task: HFTask) -> Dataset:
    def record_to_sample_hf(
        record: DatasetRecord, field_spec: HFFieldSpec = hf_task.field_spec
    ) -> Sample:
        return _record_to_sample_hf(record, field_spec)

    dataset = hf_dataset(
        path=repo_id,
        revision=revision,
        name=hf_task.config,
        split=hf_task.split,
        sample_fields=record_to_sample_hf,
    )

    # The input is copied from the Hub dataset by Inspect, not built by task
    # code, so media in it may not name files on the host: only data URIs and
    # http(s) URLs are allowed.
    check_sample_input_media(dataset, None)

    return dataset


def _record_to_sample_hf(record: DatasetRecord, field_spec: HFFieldSpec) -> Sample:
    # Handle multimodal input if input_image is specified
    if field_spec.input_image and record[field_spec.input_image] not in [None, ""]:
        text_input = record[field_spec.input]
        image_data_uri = record[field_spec.input_image]
        input_value: str | list[ChatMessage] = [
            ChatMessageUser(
                content=[
                    ContentText(text=text_input),
                    ContentImage(image=image_data_uri),
                ]
            )
        ]
    else:
        # Standard text input
        input_value = record[field_spec.input]

    sample_kwargs: dict[str, Any] = {"input": input_value}

    if target := _sanitize_target(
        record, field_spec.target, field_spec.choices is not None
    ):
        sample_kwargs["target"] = target

    if choices := _sanitize_choices(record, field_spec.choices):
        sample_kwargs["choices"] = choices

    if metadata_keys := field_spec.metadata:
        assert isinstance(metadata_keys, list)  # to appease mypy
        metadata = {name: record[name] for name in metadata_keys}
        sample_kwargs["metadata"] = metadata

    if field_spec.description is not None:
        sample_kwargs["description"] = read_description(
            record.get(field_spec.description)
        )

    return Sample(**sample_kwargs)
