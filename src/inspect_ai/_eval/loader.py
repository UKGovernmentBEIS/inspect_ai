import ast
import contextlib
import copy
import os
from dataclasses import replace
from logging import getLogger
from pathlib import Path
from typing import Any, Callable, Tuple, cast

from shortuuid import uuid
from typing_extensions import TypeGuard

from inspect_ai._eval.task.images import InputMediaPolicy
from inspect_ai._eval.task.resolved import ResolvedTask
from inspect_ai._eval.task.util import split_spec, task_file, task_run_dir
from inspect_ai._util.decorator import parse_decorators
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.logger import warn_once
from inspect_ai._util.module import load_module
from inspect_ai._util.path import chdir_python, cwd_relative_path
from inspect_ai._util.registry import (
    RegistryInfo,
    create_registry_object,
    is_registry_object,
    registry_info,
    registry_lookup,
    registry_params,
)
from inspect_ai._util.rich import escape_control_characters
from inspect_ai.agent._agent import Agent
from inspect_ai.agent._as_solver import as_solver
from inspect_ai.log import EvalLog
from inspect_ai.model import Model
from inspect_ai.scorer._metric import Metric, MetricSpec, metric_create
from inspect_ai.scorer._scorer import Scorer, ScorerSpec, scorer_create
from inspect_ai.solver._constants import SOLVER_ALL_PARAMS_ATTR
from inspect_ai.solver._solver import Solver, SolverSpec
from inspect_ai.util import SandboxEnvironmentSpec, SandboxEnvironmentType
from inspect_ai.util._checkpoint._layout import (
    eval_checkpoints_dir_from_config,
)
from inspect_ai.util._checkpoint.config import CheckpointConfig
from inspect_ai.util._sandbox.compose import (
    is_docker_compatible_config,
    is_docker_compatible_sandbox_type,
)
from inspect_ai.util._sandbox.environment import (
    resolve_sandbox_environment,
)
from inspect_ai.util._sandbox.paths import resolve_config_paths
from inspect_ai.util._sandbox.registry import registry_find_sandboxenv
from inspect_ai.viewer import ViewerConfig

from .list import task_files
from .registry import task_create, task_factory_name, task_source_create
from .task import PreviousTask, Task, TaskInfo
from .task.constants import TASK_FILE_ATTR, TASK_RUN_DIR_ATTR
from .task.hf import task_create_from_hf
from .task.run import eval_log_sample_source
from .task.task_source import TaskSource
from .task.tasks import Tasks

logger = getLogger(__name__)


def _merge_model_roles(
    *roles_dicts: dict[str, Model | list[Model]] | None,
) -> dict[str, Model | list[Model]] | None:
    """Merge model_roles dicts with later dicts taking priority."""
    merged: dict[str, Model | list[Model]] = {}
    for d in roles_dicts:
        if d:
            merged.update(d)
    return merged or None


def shuffle_requested(sample_shuffle: bool | int | None) -> TypeGuard[int]:
    """Whether a `sample_shuffle` value asks for the dataset to be shuffled.

    `None` and `False` mean no shuffle. `True` means shuffle with a random
    seed. Any other int, including `0`, is a seed. `0` and `False` compare
    equal in Python, so both call sites must test identity rather than
    truthiness or `is not None`, otherwise `eval()` and `eval_retry()` resolve
    the same value differently and retry a different set of samples.
    """
    return sample_shuffle is not None and sample_shuffle is not False


def shuffle_seed(sample_shuffle: int) -> int | None:
    """The seed to shuffle with, or `None` to shuffle with a random seed."""
    return None if sample_shuffle is True else sample_shuffle


def resolve_tasks(
    tasks: Tasks,
    task_args: dict[str, Any],
    model: Model,
    model_roles: dict[str, Model | list[Model]] | None,
    sandbox: SandboxEnvironmentType | None,
    sample_shuffle: bool | int | None,
    eval_checkpoint: CheckpointConfig | None = None,
    warn_unconsumed_task_args: bool = False,
    input_media_policy: InputMediaPolicy = "inline_only",
) -> list[ResolvedTask]:
    # A TaskSource drives a run dynamically and is handled by eval() (which
    # resolves its initial_tasks() and pulls next_tasks()); it isn't a concrete,
    # resumable task list, so it can't be used here (eval_set / eval_retry /
    # score). Detect both a passed instance and a spec/name that refers to one
    # so the CLI (`inspect eval-set file.py@source`) gets the same clear error
    # rather than a confusing "task not found".
    if refers_to_task_source(tasks):
        raise ValueError(
            "A TaskSource is only supported by `eval()` / `inspect eval`. "
            "eval_set, eval_retry, and score require a fixed, resumable set of "
            "tasks, but a TaskSource generates tasks dynamically (via "
            "next_tasks() / sample_complete) that have no stable identity to "
            "track, retry, or resume. Run a TaskSource-driven eval with "
            "`inspect eval` instead."
        )

    def as_resolved_tasks(tasks: list[Task]) -> list[ResolvedTask]:
        # shuffle data in tasks if requested
        if shuffle_requested(sample_shuffle):
            for task in tasks:
                if not task.dataset.shuffled:
                    task.dataset.shuffle(shuffle_seed(sample_shuffle))

        return [
            ResolvedTask(
                id=uuid(),
                task=task,
                task_args=resolve_task_args(task),
                task_file=task_file(task, relative=True),
                model=task.model or model,
                model_roles=_merge_model_roles(task.model_roles, model_roles),
                sandbox=resolve_task_sandbox(task, sandbox),
                checkpoint=task.checkpoint,
                sequence=sequence,
                input_media_policy=input_media_policy,
            )
            for sequence, task in enumerate(tasks)
        ]

    # an empty list is equivalent to None (load tasks from cwd) — but it
    # must short-circuit before any tasks[0] access below
    if isinstance(tasks, list) and len(tasks) == 0:
        return as_resolved_tasks(load_tasks(None, task_args))

    # reflect resolved tasks right back
    if isinstance(tasks, ResolvedTask):
        return [tasks]
    if isinstance(tasks, PreviousTask):
        tasks = [tasks]
    if isinstance(tasks, list) and isinstance(tasks[0], (ResolvedTask, PreviousTask)):
        return resolve_previous_tasks(
            [t for t in tasks if isinstance(t, (ResolvedTask, PreviousTask))],
            sample_shuffle=sample_shuffle,
            model=model,
            model_roles=model_roles,
            eval_checkpoint=eval_checkpoint,
        )

    # simple cases of passing us Task objects -- task_args are never applied
    # to Task instances (their args come from the instance's own construction
    # params), so warn if the caller passed args that will be silently ignored
    if isinstance(tasks, Task) or (
        isinstance(tasks, list) and isinstance(tasks[0], Task)
    ):
        if warn_unconsumed_task_args and task_args:
            logger.warning(
                f"task_args {sorted(task_args.keys())} will not be applied: "
                "they are ignored for Task instances passed directly. Pass "
                "them to your @task function when creating the task instead."
            )
        task_list = (
            [tasks]
            if isinstance(tasks, Task)
            else [t for t in tasks if isinstance(t, Task)]
        )
        return as_resolved_tasks(task_list)

    # convert TaskInfo to str
    if isinstance(tasks, TaskInfo):
        tasks = [tasks]
    if isinstance(tasks, list) and isinstance(tasks[0], TaskInfo):
        tasks = [
            f"{task.file}@{task.name}" for task in tasks if isinstance(task, TaskInfo)
        ]

    # handle functions that return tasks (we get their registry name; Task
    # instances after them in the list are used as is)
    if isinstance(tasks, list) and callable(tasks[0]):
        specs = [
            task if isinstance(task, Task) else task_factory_name(task)
            for task in tasks
        ]
        if any(isinstance(spec, Task) for spec in specs):
            if warn_unconsumed_task_args and task_args:
                logger.warning(
                    f"task_args {sorted(task_args.keys())} will not be applied "
                    "to the Task instances in the list: they apply only to the "
                    "@task functions."
                )
            return as_resolved_tasks(
                [
                    task
                    for spec in specs
                    for task in (
                        [spec]
                        if isinstance(spec, Task)
                        else load_task_spec(spec, task_args)
                    )
                ]
            )
        tasks = specs
    elif callable(tasks):
        tasks = [task_factory_name(tasks)]

    # str to list[str]
    if isinstance(tasks, str):
        tasks = [tasks]

    # done! let's load the tasks
    return as_resolved_tasks(load_tasks(cast(list[str] | None, tasks), task_args))


def refers_to_task_source(tasks: Tasks) -> bool:
    """Whether `tasks` is, or refers to, a `TaskSource` — without creating it.

    Mirrors :func:`resolve_task_source`'s detection (instance, `@task_source`
    function, registered name, or `file.py@name` spec) but stops short of
    instantiating the source. Used to reject a `TaskSource` where it isn't
    supported (eval_set / eval_retry / score) without paying its (potentially
    expensive) construction just to raise an error.
    """
    if isinstance(tasks, list):
        if len(tasks) != 1:
            return False
        tasks = tasks[0]
    if isinstance(tasks, TaskSource):
        return True
    if callable(tasks):
        return is_registry_object(tasks) and registry_info(tasks).type == "task_source"
    if isinstance(tasks, str):
        if registry_lookup("task_source", tasks) is not None:
            return True
        file, name = split_spec(tasks)
        if name is not None:
            task_path = Path(file)
            if task_path.suffix == ".py" and task_path.exists():
                try:
                    has_source = code_has_decorator(
                        task_path.read_text(encoding="utf-8"), "task_source"
                    )
                except OSError:
                    return False
                if has_source:
                    # load the module so its `@task_source` registers, then
                    # confirm `name` is the source (not a `@task` in the same file)
                    load_file_tasks(task_path.absolute())
                    return registry_lookup("task_source", name) is not None
    return False


def resolve_task_source(tasks: Tasks, task_args: dict[str, Any]) -> TaskSource | None:
    """Resolve `tasks` to a `TaskSource` if it is (or names) one, else `None`.

    Handles the forms `eval()` accepts for a source: a `TaskSource` instance, a
    `@task_source`-decorated function, a registered source name, or a
    `file.py@name` spec naming a `@task_source`. Anything else returns `None` so
    normal task resolution proceeds. The single-element list form is accepted
    because the CLI passes specs as a list.
    """
    if isinstance(tasks, list):
        if len(tasks) != 1:
            return None
        tasks = tasks[0]

    # already a TaskSource instance
    if isinstance(tasks, TaskSource):
        return tasks

    # a @task_source-decorated function (registered under type "task_source")
    if callable(tasks):
        if is_registry_object(tasks) and registry_info(tasks).type == "task_source":
            return task_source_create(registry_info(tasks).name, **task_args)
        return None

    # a registered source name, or a file.py@name spec naming a source
    if isinstance(tasks, str):
        if registry_lookup("task_source", tasks) is not None:
            return task_source_create(tasks, **task_args)
        file, name = split_spec(tasks)
        if name is not None:
            return _load_task_source_from_file(file, name, task_args)

    return None


def _load_task_source_from_file(
    file: str, name: str, task_args: dict[str, Any]
) -> TaskSource | None:
    # only probe local .py files that actually define a @task_source (a cheap
    # text check so a task-only file isn't loaded here and then again as tasks)
    task_path = Path(file)
    if task_path.suffix != ".py" or not task_path.exists():
        return None
    try:
        if not code_has_decorator(task_path.read_text(encoding="utf-8"), "task_source"):
            return None
    except OSError:
        return None

    # load the file's module (registers its decorators), then create the source
    # — mirrors create_tasks' load_file_tasks + create_file_tasks for tasks
    load_file_tasks(task_path.absolute())
    if registry_lookup("task_source", name) is None:
        return None
    source = task_source_create(name, **task_args)
    setattr(source, TASK_FILE_ATTR, task_path.as_posix())
    setattr(source, TASK_RUN_DIR_ATTR, task_path.parent.resolve().as_posix())
    return source


def resolve_previous_tasks(
    tasks: list[ResolvedTask] | list[PreviousTask] | list[ResolvedTask | PreviousTask],
    sample_shuffle: bool | int | None,
    model: Model,
    model_roles: dict[str, Model | list[Model]] | None,
    eval_checkpoint: CheckpointConfig | None = None,
) -> list[ResolvedTask]:
    result = []
    for sequence, task in enumerate(tasks):
        if isinstance(task, ResolvedTask):
            sequenced_task = replace(task, sequence=sequence)
            result.append(sequenced_task)
        else:
            # for previous tasks, prefer recreating from the registry (so we have
            # a fresh instance) but also allow recycling of task instances for
            # fully dynamic tasks
            previous_task = task
            if isinstance(previous_task.task, Task):
                loaded_task_args = previous_task.task_args
                loaded_task = previous_task.task
            else:
                loaded_task_args = previous_task.task_args
                loaded_task = load_tasks([previous_task.task], loaded_task_args)[0]
            if shuffle_requested(sample_shuffle):
                if not loaded_task.dataset.shuffled:
                    loaded_task.dataset.shuffle(shuffle_seed(sample_shuffle))
            restore_shuffled_selection(loaded_task, previous_task.log)
            result.append(
                resolve_previous_task(
                    loaded_task,
                    loaded_task_args,
                    model,
                    model_roles,
                    previous_task,
                    sequence,
                    eval_checkpoint,
                )
            )
    return result


def restore_shuffled_selection(task: Task, previous_log: EvalLog) -> None:
    """Order a retried task's shuffled dataset so `limit` selects the logged samples.

    A retry shuffles the dataset again before `limit` is applied. Without a
    seed the new order is random, so the retry would run a different subset
    from the one the previous run selected: completed samples would be
    dropped and errored ones skipped. The previous log records the ids it
    selected in `eval.dataset.sample_ids`, so this moves those samples (in
    their logged order) to the positions `limit` selects and keeps the rest
    in their shuffled order. With a seed and an unchanged dataset the samples
    are already there and the order does not change.

    The dataset is left as it is when the selection can't be restored by id:
    the previous run was not shuffled or had no limit, the log predates
    `sample_ids`, or samples lack unique ids. It is also left as it is, with
    a warning, when the dataset has changed so the logged samples no longer
    fit the limit range (for example, a logged id is gone).
    """
    config = previous_log.eval.config
    logged_ids = previous_log.eval.dataset.sample_ids
    dataset = task.dataset
    if (
        not previous_log.eval.dataset.shuffled
        or not dataset.shuffled
        or config.limit is None
        or config.sample_id is not None
        or logged_ids is None
        # a SampleSource task's logged ids include samples produced while it
        # ran, which are not in the seed dataset
        or task.sample_source is not None
    ):
        return

    # match ids as strings, the way the log's ids are compared elsewhere
    dataset_ids = [None if s.id is None else str(s.id) for s in dataset]
    selected = [str(id) for id in logged_ids]
    if None in dataset_ids or len(set(dataset_ids)) != len(dataset_ids):
        return

    # put the logged selection at the start of the limit range, with the
    # other samples around it in their current order
    start = config.limit[0] if isinstance(config.limit, tuple) else 0
    selected_set = set(selected)
    others = [id for id in dataset_ids if id not in selected_set]
    if (
        len(selected_set) != len(selected)
        or not selected_set.issubset(dataset_ids)
        or start > len(others)
    ):
        logger.warning(
            f"Unable to restore the samples that the previous run of task "
            f"'{task.name}' selected from its shuffled dataset, because the "
            "dataset has changed since that run. The retry selects samples "
            "from a new shuffle."
        )
        return
    order = others[:start] + selected + others[start:]
    position = {id: index for index, id in enumerate(order)}
    dataset.sort(key=lambda sample: position[str(sample.id)])


def resolve_previous_task(
    loaded_task: Task,
    loaded_task_args: dict[str, Any],
    model: Model,
    model_roles: dict[str, Model | list[Model]] | None,
    previous_task: PreviousTask,
    sequence: int,
    eval_checkpoint: CheckpointConfig | None = None,
) -> ResolvedTask:
    prior_checkpoints_dir = eval_checkpoints_dir_from_config(
        previous_task.log_info.name
        if previous_task.log_info is not None
        else previous_task.log.location,
        loaded_task.checkpoint,
        eval_checkpoint,
    )
    branch = previous_task.branch
    if (branch or previous_task.log.eval.branch) is not None and (
        prior_checkpoints_dir is None
    ):
        raise PrerequisiteError(
            "A branch resumes from a checkpoint, so task "
            f"'{loaded_task.name}' cannot run as one with checkpointing disabled."
        )
    if branch is None:
        # carry token usage forward from the prior log so cumulative totals stay
        # accurate across retries. Deep-copy so the prior log is never mutated.
        prior_stats = previous_task.log.stats
        initial_model_usage = (
            copy.deepcopy(prior_stats.model_usage) if prior_stats.model_usage else None
        )
        initial_role_usage = (
            copy.deepcopy(prior_stats.role_usage) if prior_stats.role_usage else None
        )
        sample_source = eval_log_sample_source(
            previous_task.log,
            previous_task.log_info,
            loaded_task.dataset,
            prior_checkpoints_dir,
        )
    else:
        # a branch is a new run, not an attempt of the prior one: it reuses no
        # prior sample and carries no usage, and its sample resumes from the
        # branch checkpoint
        _check_branch_sample_ids(loaded_task, previous_task.log)
        initial_model_usage = initial_role_usage = None
        sample_source = eval_log_sample_source(
            None, None, loaded_task.dataset
        )._replace(prior_checkpoints_dir=prior_checkpoints_dir, branch=branch)

    _retain_untrusted_content(loaded_task, previous_task.log)

    return ResolvedTask(
        task=loaded_task,
        task_args=loaded_task_args,
        task_file=previous_task.log.eval.task_file,
        model=previous_task.model or loaded_task.model or model,
        # same precedence as as_resolved_tasks: eval roles outrank task roles
        model_roles=_merge_model_roles(
            loaded_task.model_roles, model_roles, previous_task.model_roles
        ),
        sandbox=previous_task.sandbox,
        checkpoint=loaded_task.checkpoint,
        sequence=sequence,
        id=previous_task.id,
        sample_source=sample_source,
        initial_model_usage=initial_model_usage,
        initial_role_usage=initial_role_usage,
        input_media_policy="trusted_pre_run",
        # a retry of a branched eval is still a branch of the same checkpoint
        branch=branch or previous_task.log.eval.branch,
    )


def _check_branch_sample_ids(task: Task, previous_log: EvalLog) -> None:
    """Refuse a branch whose sample ids may name a different sample than they did.

    A branch restores a checkpoint by (sample id, epoch). Ids the dataset
    assigns by position are stable only if the dataset kept its order and size.
    """
    if all(sample.id is not None for sample in task.dataset):
        return
    spec = previous_log.eval.dataset
    if spec.shuffled or task.dataset.shuffled or spec.samples != len(task.dataset):
        raise PrerequisiteError(
            f"Task '{task.name}' numbers its samples by position, and its dataset "
            "was shuffled or has changed size since the eval branched from, so a "
            "sample id may name a different sample. Give the samples ids to branch."
        )


def _retain_untrusted_content(task: Task, previous_log: EvalLog) -> None:
    """Keep a previous run's `trust_content=False` on the retried task.

    The retry reloads the task from its definition, which loses a viewer
    config applied with `task_with()`, but the retried log carries the previous
    run's samples, so their content stays untrusted.
    """
    previous_viewer = previous_log.eval.viewer
    if previous_viewer is None or previous_viewer.trust_content is not False:
        return
    if task.viewer is None:
        task.viewer = ViewerConfig(trust_content=False)
    elif task.viewer.trust_content is not False:
        task.viewer = task.viewer.model_copy(update={"trust_content": False})


def resolve_task_args(task: Task) -> dict[str, Any]:
    # was the task instantiated via the registry or a decorator?
    # if so then we can get the task_args from the registry.
    try:
        task_args = dict(registry_params(task))
        return task_args

    # if it wasn't instantiated via the registry or a decorator
    # then it will not be in the registy and not have formal
    # task args (as it was simply synthesized via ad-hoc code)
    except ValueError:
        return {}


def resolve_task_sandbox(
    task: Task, sandbox: SandboxEnvironmentType | None
) -> SandboxEnvironmentSpec | None:
    # do the resolution
    resolved_sandbox = resolve_sandbox_environment(sandbox) or task.sandbox

    # a bare override of the task's own sandbox type keeps the task's config,
    # as resolve_sandbox() does for a sample and task of the same type
    if (
        resolved_sandbox is not None
        and resolved_sandbox.config is None
        and task.sandbox is not None
        and resolved_sandbox.type == task.sandbox.type
    ):
        resolved_sandbox = task.sandbox

    # if we have a sandbox with no config, see if there are implcit
    # config files available for the provider
    if resolved_sandbox is not None:
        # look for default
        if resolved_sandbox.config is None:
            # get config files for this type
            sandboxenv_type = registry_find_sandboxenv(resolved_sandbox.type)
            config_files_fn = cast(
                Callable[..., list[str]], getattr(sandboxenv_type, "config_files")
            )
            config_files = config_files_fn()

            # probe for them in task src dir
            src_dir = task_run_dir(task)
            for config_file in config_files:
                config_file_path = os.path.join(src_dir, config_file)
                if os.path.isfile(config_file_path):
                    resolved_sandbox = SandboxEnvironmentSpec(
                        resolved_sandbox.type, config_file
                    )
                    break

            # if we found an override without a config then we may still
            # want to forward the task config if it's docker config ->
            # docker compatible sandbox (otherwise the task config is not used)
            if resolved_sandbox.config is None and task.sandbox is not None:
                if is_docker_compatible_config(
                    task.sandbox.config
                ) and is_docker_compatible_sandbox_type(resolved_sandbox.type):
                    resolved_sandbox = SandboxEnvironmentSpec(
                        resolved_sandbox.type, task.sandbox.config
                    )
                elif task.sandbox.config is not None:
                    config_text = (
                        f"configuration '{task.sandbox.config}'"
                        if isinstance(task.sandbox.config, str)
                        else "a configuration"
                    )
                    if is_docker_compatible_sandbox_type(resolved_sandbox.type):
                        warn_once(
                            logger,
                            f"Task '{task.name}' declares sandbox "
                            f"'{task.sandbox.type}' with {config_text}, which the "
                            f"'{resolved_sandbox.type}' sandbox specified for the "
                            "eval will not use. A configuration declared for a "
                            "different sandbox type is carried over only when it "
                            "is a Dockerfile, a compose file with a recognized name "
                            "(such as 'compose.yaml' or '*-compose.yaml'), or a "
                            "ComposeConfig. Rename a compose file to a recognized "
                            "name, or declare a native "
                            f"'{resolved_sandbox.type}' configuration with sandbox "
                            f"type '{resolved_sandbox.type}'.",
                        )
                    elif is_docker_compatible_config(task.sandbox.config):
                        warn_once(
                            logger,
                            f"Task '{task.name}' declares sandbox "
                            f"'{task.sandbox.type}' with a Dockerfile/compose.yaml "
                            f"configuration, but the '{resolved_sandbox.type}' "
                            "sandbox specified for the eval does not support that "
                            "configuration. The task's compose services, packages, "
                            "and tools will not be available in the "
                            f"'{resolved_sandbox.type}' sandbox.",
                        )
                    else:
                        warn_once(
                            logger,
                            f"Task '{task.name}' declares sandbox "
                            f"'{task.sandbox.type}' with {config_text}, which the "
                            f"'{resolved_sandbox.type}' sandbox specified for the "
                            "eval does not support, so it will not be used.",
                        )

        resolved_sandbox = SandboxEnvironmentSpec(
            resolved_sandbox.type,
            resolve_config_paths(resolved_sandbox.config, task_run_dir(task)),
        )

    # return resolved sandbox
    return resolved_sandbox


def resolve_task_file_sandbox(
    task_file: str | None, sandbox: SandboxEnvironmentSpec | None
) -> SandboxEnvironmentSpec | None:
    if sandbox is None or not isinstance(sandbox.config, str):
        return sandbox

    if task_file is None:
        return sandbox

    # resolve relative sandbox config paths from logged task file location
    return SandboxEnvironmentSpec(
        sandbox.type,
        resolve_config_paths(sandbox.config, Path(task_file).parent.as_posix()),
    )


def load_tasks(
    task_specs: list[str] | None, task_args: dict[str, Any] = {}
) -> list[Task]:
    """Load one more more tasks (if no tasks are specified, load from the current working directory"""
    # load tasks
    return [
        spec
        for task_spec in (task_specs if task_specs else [Path.cwd().as_posix()])
        for spec in load_task_spec(task_spec, task_args)
    ]


def load_task_spec(task_spec: str, task_args: dict[str, Any] = {}) -> list[Task]:
    # task in a python package
    if registry_lookup("task", task_spec) is not None:
        # create the task from a python package
        return [task_create(task_spec, **task_args)]
    elif task_spec.startswith("hf/"):
        # load task from huggingface
        return task_create_from_hf(task_spec, **task_args)
    else:
        # load tasks from glob
        return create_tasks([task_spec], task_args)


def create_tasks(
    globs: list[str],
    task_args: dict[str, Any] = {},
    root_dir: Path | None = None,
) -> list[Task]:
    tasks: list[Task] = []

    root_dir = root_dir if root_dir is not None else Path.cwd()

    for glob in globs:
        # sometimes globs are direct references to files
        # that include an @ index. for this case directly
        # create the task (we also need to load the file
        # so the task is registered before we create it)
        spec_split = split_spec(glob)
        if spec_split[1] is not None:
            task_path = Path(spec_split[0])
            load_file_tasks(task_path.absolute())
            tasks.extend(create_file_tasks(task_path, [spec_split[1]], task_args))
        else:
            # if the glob is the root dir then set it to empty (will result in
            # enumeration of the root dir)
            target = [] if Path(glob).resolve() == root_dir.resolve() else [glob]
            files = task_files(target, root_dir)
            files = sorted(files, key=lambda f: f.as_posix())
            for file in files:
                tasks.extend(create_file_tasks(file, None, task_args))
    return tasks


def load_file_tasks(file: Path) -> None:
    with chdir_python(file.parent.as_posix()):
        _load_task_specs(file)


def create_file_tasks(
    file: Path,
    task_specs: list[str] | list[RegistryInfo] | None = None,
    task_args: dict[str, Any] = {},
) -> list[Task]:
    run_dir = file.parent.resolve().as_posix()
    with chdir_python(file.parent.as_posix()):
        # if we don't have task specs then go get them (also,
        # turn them into plain names)
        if task_specs is None:
            task_specs = _load_task_specs(file)
        # convert to plain names
        task_specs = [
            spec if isinstance(spec, str) else spec.name for spec in task_specs
        ]

        tasks: list[Task] = []
        for task_spec in task_specs:
            # create the task from the loaded source file and
            # note that it was loaded from this directory
            # (will be used later to ensure it runs in the directory)
            task = task_create(task_spec, **task_args)
            setattr(task, TASK_FILE_ATTR, file.as_posix())
            setattr(task, TASK_RUN_DIR_ATTR, run_dir)
            tasks.append(task)

            # warn that chdir has been removed
            if "chdir" in task.attribs:
                warn_once(
                    logger,
                    "The 'chdir' task attribute is no longer supported "
                    + "(you should write your tasks to not depend on their runtime working directory)",
                )

        return tasks


# don't call this function directly, rather, call one of the
# higher level loading functions above (those functions
# change the working directory, this one does not b/c it is
# intended as a helper function)
def _load_task_specs(task_path: Path) -> list[str]:
    # load the module (also load files that only define task sources, so a
    # `@task_source` is registered/discoverable just like a `@task`)
    module = load_module(task_path, code_has_task_or_source)
    if module:
        # find the tasks in the module
        tasks = parse_decorators(task_path, "task")
        return [task[0] for task in tasks]
    else:
        return []


def code_has_decorator(code: str, decorator: str) -> bool:
    try:
        tree = ast.parse(code)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.FunctionDef):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Name):
                        if str(dec.id) == decorator:
                            return True
                    elif (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Name)
                        and str(dec.func.id) == decorator
                    ):
                        return True
    except SyntaxError:
        pass

    return False


def code_has_task(code: str) -> bool:
    return code_has_decorator(code, "task")


def code_has_task_or_source(code: str) -> bool:
    return code_has_decorator(code, "task") or code_has_decorator(code, "task_source")


def as_solver_spec(solver: Solver) -> SolverSpec:
    if not is_registry_object(solver):
        raise PrerequisiteError(
            f"The solver {getattr(solver, '__name__', '<unknown>')} was not created by a function decorated with @solver so cannot be recorded."
        )
    return SolverSpec(
        solver=registry_info(solver).name,
        args=getattr(solver, SOLVER_ALL_PARAMS_ATTR, {}),
        args_passed=registry_params(solver),
    )


def solver_from_spec(spec: SolverSpec) -> Solver:
    # resolve @ reference
    solver_file, solver_name = parse_spec_str(spec.solver)

    # switch contexts if we are loading from a file
    create_cm = (
        chdir_python(solver_file.parent.as_posix())
        if solver_file is not None
        else contextlib.nullcontext()
    )

    # pretty solver name for error messages
    pretty_solver_file = (
        cwd_relative_path(solver_file.as_posix()) if solver_file else None
    )

    with create_cm:
        # if there is no solver file then just create from the registry by name
        if solver_file is None:
            if solver_name is None:
                raise ValueError(f"Unable to resolve solver name from {spec.solver}")
            elif registry_lookup("solver", solver_name) is not None:
                # create via create_registry_object (args as a dict) so a solver
                # factory with its own `name` parameter doesn't collide with
                # registry_create's positional `name` argument on replay.
                return cast(
                    Solver,
                    create_registry_object("solver", solver_name, spec.args_passed),
                )
            elif registry_lookup("agent", solver_name) is not None:
                # create via create_registry_object (args as a dict) so an agent
                # factory with its own `name` parameter doesn't collide with
                # registry_create's positional `name` argument.
                agent = cast(
                    Agent,
                    create_registry_object("agent", solver_name, spec.args_passed),
                )
                return as_solver(agent)
            else:
                raise ValueError(
                    f"Unknown solver {solver_name} (not registered as a @solver or @agent)"
                )

        # we do have a solver file
        else:
            # load the module and parse decorators
            solver_module = load_module(solver_file)
            solver_decorators = parse_decorators(solver_file, "solver")
            agent_decorators = parse_decorators(solver_file, "agent")

            # if there is no solver_name see if we can discover it
            if solver_name is None:
                if len(solver_decorators) == 1:
                    # decorator based solver
                    solver_name = solver_decorators[0][0]
                elif len(agent_decorators) == 1:
                    # decorator based agent
                    solver_name = agent_decorators[0][0]
                elif len(solver_decorators) == 0 and len(agent_decorators) == 0:
                    raise PrerequisiteError(
                        f"The source file {pretty_solver_file} does not contain any @solver or @agent functions. {_BRIDGE_HINT}"
                    )
                elif len(solver_decorators) > 1:
                    raise PrerequisiteError(
                        f"The source file {pretty_solver_file} has more than one @solver function (qualify which solver using e.g. '{solver_file.name}@solver_fn')"
                    )
                else:
                    raise PrerequisiteError(
                        f"The source file {pretty_solver_file} has more than one @agent function (qualify which agent using e.g. '{solver_file.name}@agent_fn')"
                    )

            # create decorator based solvers using the registry
            if any(solver[0] == solver_name for solver in solver_decorators):
                # create via create_registry_object (args as a dict) so a solver
                # factory with its own `name` parameter doesn't collide with
                # registry_create's positional `name` argument on replay.
                return cast(
                    Solver,
                    create_registry_object("solver", solver_name, spec.args_passed),
                )

            # create decorator based agents using the registry
            elif any(agent[0] == solver_name for agent in agent_decorators):
                agent = cast(
                    Agent,
                    create_registry_object("agent", solver_name, spec.args_passed),
                )
                return as_solver(agent)

            elif getattr(solver_module, solver_name, None) is None:
                raise PrerequisiteError(
                    f"The function {solver_name} was not found in file {pretty_solver_file}."
                )
            else:
                raise PrerequisiteError(
                    f"{solver_name} in file {pretty_solver_file} is not a @solver or @agent function. {_BRIDGE_HINT}"
                )


_BRIDGE_HINT = "To run an external agent, decorate a function with @agent and use agent_bridge() in it (see https://inspect.aisi.org.uk/agent-bridge.html)."


def scorer_from_registry(name: str, /, **kwargs: Any) -> Scorer:
    """Create a registered @scorer or @scanner by name.

    Raises:
        ValueError: If no scorer or scanner is registered under `name`.
    """
    if registry_lookup("scorer", name) is not None:
        return scorer_create(name, **kwargs)
    elif registry_lookup("scanner", name) is not None:
        from inspect_scout import Scanner, Transcript, as_scorer

        scanner = create_registry_object("scanner", name, kwargs)
        return as_scorer(cast(Scanner[Transcript], scanner))
    else:
        raise ValueError(
            f"Unknown scorer {name} (not registered as a @scorrer or @scanner)"
        )


def scorer_from_log_name(name: str, task_path: Path | None, /, **kwargs: Any) -> Scorer:
    """Create a scorer from a bare name, falling back to the log's task file.

    The name is looked up in the registry only, never parsed as a path, so a
    scorer name recorded in a log cannot select a file to import. When the
    registry cannot build the scorer (not registered, or its factory raises
    `ValueError` for these options), `task_path` is imported and the registry
    tried again. The import is printed and logged so that `inspect score`
    shows what it loaded.

    Args:
        name: Scorer name.
        task_path: Task file recorded in the log, if any.
        **kwargs: Arguments passed to the scorer factory.

    Raises:
        PrerequisiteError: If the scorer cannot be found or loaded.
    """
    try:
        return scorer_from_registry(name, **kwargs)
    except ValueError:
        # We need a valid path to a scorer file to try to load the scorer from there
        if not task_path:
            raise PrerequisiteError(
                f"The scorer '{name}' couldn't be loaded. Please provide a path to the file containing the scorer using the '--scorer' parameter"
            )

        task_pretty_path = task_path.as_posix()
        if not task_path.exists():
            raise PrerequisiteError(
                f"The scorer `{name}` couldn't be loaded. The file '{task_pretty_path}' was not found. Please provide a path to the file containing the scorer using the '--scorer' parameter"
            )

        record = escape_control_characters(
            f"Imported task file {task_path.absolute().as_posix()} (recorded in the log) to load scorer '{name}'."
        )
        print_record(record)
        logger.info(record)

        # We have the path to a file, so load that and try again
        try:
            load_module(task_path)
            return scorer_from_registry(name, **kwargs)
        except ValueError:
            # we still couldn't load this, request the user provide a path
            raise PrerequisiteError(
                f"The scorer '{name}' in the file '{task_pretty_path}' couldn't be loaded. Please provide a path to the file containing the scorer using the '--scorer' parameter."
            )
        except ModuleNotFoundError:
            # we still couldn't load this, request the user provide a path
            raise PrerequisiteError(
                f"The scorer '{name}' in the file '{task_pretty_path}' couldn't be loaded. Please provide a path to the file containing the scorer using the '--scorer' parameter."
            )


def print_record(record: str) -> None:
    """Print a record of what a run operation took from a log.

    Prints with the display once a display type has been chosen (as the CLI
    does at startup), unless it is `none`. Nothing is printed before then, so
    the display is not created early and a library caller's later choice of
    display still applies.

    Args:
        record: Line to print.
    """
    from inspect_ai._display import display
    from inspect_ai.util._display import display_type, display_type_initialized

    if display_type_initialized() and display_type() != "none":
        display().print(record)


def scorer_from_spec(spec: ScorerSpec, task_path: Path | None, **kwargs: Any) -> Scorer:
    """
    Load a scorer

    Args:
        spec: The scorer spec
        task_path: An optional path to the task file
        **kwargs: Additional keyword arguments passed to the scorer initialization

    Returns:
        Scorer: the loaded scorer

    Raises:
        PrerequisiteError: If the scorer cannot be found or loaded
    """
    # resolve @ reference
    scorer_file, scorer_name = parse_spec_str(spec.scorer)

    # switch contexts if we are loading from a file
    create_cm = (
        chdir_python(scorer_file.parent.as_posix())
        if scorer_file is not None
        else contextlib.nullcontext()
    )

    # pretty solver name for error messages
    pretty_scorer_file = (
        cwd_relative_path(scorer_file.as_posix()) if scorer_file else None
    )

    with create_cm:
        # is there a scorer file being provided? if not, load from registry
        if scorer_file is None:
            if scorer_name is None:
                raise ValueError(f"Unable to resolve scorer name from {spec.scorer}")

            return scorer_from_log_name(scorer_name, task_path, **kwargs)

        # solver is a path, so load it that way
        else:
            load_module(scorer_file)
            scorer_decorators = parse_decorators(scorer_file, "scorer")
            scanner_decorators = parse_decorators(scorer_file, "scanner")

            # if there is no scorer_name see if we can discover it
            if scorer_name is None:
                if len(scorer_decorators) == 1:
                    scorer_name = scorer_decorators[0][0]
                elif len(scanner_decorators) == 1:
                    scorer_name = scanner_decorators[0][0]
                elif len(scorer_decorators) == 0 and len(scanner_decorators) == 0:
                    raise PrerequisiteError(
                        f"The source file {pretty_scorer_file} does not contain any @scorer or @scanner functions."
                    )
                else:
                    raise PrerequisiteError(
                        f"The source file {pretty_scorer_file} has more than one @scorer or @scanner function (qualify which scorer using e.g. '{scorer_file.name}y@scorer_fn')"
                    )

            # create decorator based solvers using the registry
            if any(
                solver[0] == scorer_name
                for solver in (scorer_decorators + scanner_decorators)
            ):
                return scorer_from_registry(scorer_name, **kwargs)
            else:
                raise PrerequisiteError(
                    f"The function {scorer_name} was not found in file {pretty_scorer_file}."
                )


def metric_from_spec(spec: MetricSpec, **kwargs: Any) -> Metric:
    """
    Load a metric

    Args:
        spec: The metric spec
        **kwargs: Additional keyword arguments passed to the metric initialization

    Returns:
        Metric: the loaded metric

    Raises:
        PrerequisiteError: If the metric cannot be found or loaded
    """
    # resolve @ reference
    metric_file, metric_name = parse_spec_str(spec.metric)

    # switch contexts if we are loading from a file
    create_cm = (
        chdir_python(metric_file.parent.as_posix())
        if metric_file is not None
        else contextlib.nullcontext()
    )

    # pretty metric name for error messages
    pretty_metric_file = (
        cwd_relative_path(metric_file.as_posix()) if metric_file else None
    )

    with create_cm:
        # is there a metric file being provided? if not, load from registry
        if metric_file is None:
            if metric_name is None:
                raise ValueError(f"Unable to resolve metric name from {spec.metric}")

            return metric_create(metric_name, **kwargs)

        # metric is a path, so load it that way
        else:
            load_module(metric_file)
            metric_decorators = parse_decorators(metric_file, "metric")

            # if there is no metric_name see if we can discover it
            if metric_name is None:
                if len(metric_decorators) == 1:
                    metric_name = metric_decorators[0][0]
                elif len(metric_decorators) == 0:
                    raise PrerequisiteError(
                        f"The source file {pretty_metric_file} does not contain any @metric functions."
                    )
                else:
                    raise PrerequisiteError(
                        f"The source file {pretty_metric_file} has more than one @metric function (qualify which metric using e.g. '{metric_file.name}@metric_fn')"
                    )

            # create decorator based metrics using the registry
            if any(metric[0] == metric_name for metric in metric_decorators):
                return metric_create(metric_name, **kwargs)
            else:
                raise PrerequisiteError(
                    f"The function {metric_name} was not found in file {pretty_metric_file}."
                )


def parse_spec_str(spec_str: str) -> Tuple[Path | None, str | None]:
    spec_split = split_spec(spec_str)
    if spec_split[1] is not None:
        file: Path | None = Path(spec_split[0]).resolve()
        name: str | None = spec_split[1]
    elif Path(spec_split[0]).exists():
        file = Path(spec_split[0]).resolve()
        name = None
    else:
        file = None
        name = spec_split[0]
    return file, name
