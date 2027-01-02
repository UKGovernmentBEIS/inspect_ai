import inspect
import logging
import os
from functools import wraps
from pathlib import Path
from typing import Any, Callable, NamedTuple, TypeVar, cast, overload

from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.package import get_installed_package_name
from inspect_ai._util.registry import (
    RegistryInfo,
    create_registry_object,
    extract_named_params,
    registry_add,
    registry_info,
    registry_lookup,
    registry_name,
    registry_tag,
    set_return_annotation,
)

from .eval_set_pruning import (
    TASK_PLACEHOLDER_ATTR,
    TaskPlaceholder,
    prune_task_call,
    task_construction,
)
from .task import Task
from .task.constants import (
    TASK_ALL_PARAMS_ATTR,
    TASK_FILE_ATTR,
    TASK_MODULE_DIR_ATTR,
    TASK_RUN_DIR_ATTR,
    TASK_SANDBOX_FROM_CALLER_ATTR,
)
from .task.task_source import TaskSource

MODEL_PARAM = "model"

logger = logging.getLogger(__name__)


TaskType = TypeVar("TaskType", bound=Callable[..., Task])


def task_register(
    task: TaskType, name: str, attribs: dict[str, Any], params: list[str]
) -> TaskType:
    r"""Register a task.

    Args:
        task (TaskType):
            function that returns a Task or class
            deriving from Task
        name (str): Name of task
        attribs (dict[str,Any]): Attributes of task decorator
        params (list[str]): Task parameter names

    Returns:
        Task with registry attributes.
    """
    registry_add(
        task,
        RegistryInfo(
            type="task", name=name, metadata=dict(attribs=attribs, params=params)
        ),
    )
    return task


class _TaskDefinition(NamedTuple):
    file: str
    file_id: tuple[int, int]
    qualname: str


def _task_definition(factory: object) -> _TaskDefinition | None:
    """Source file and qualified name of a task function or class.

    Returns None when the definition can't be identified: the source isn't a
    file on disk (e.g. a notebook cell), or a class's module isn't in
    `sys.modules`.
    """
    obj = inspect.unwrap(cast(Callable[..., Any], factory))
    qualname = getattr(obj, "__qualname__", "")
    try:
        file = inspect.getsourcefile(obj)
        stat = os.stat(file) if file else None
    except (TypeError, OSError):
        return None
    if not qualname or file is None or stat is None:
        return None
    return _TaskDefinition(file, (stat.st_dev, stat.st_ino), qualname)


def task_factory_name(factory: object) -> str:
    """Registry name of a task function or class passed to `eval()`.

    The task is then created by looking this name up, as for a task name
    passed as a string. That finds the last task registered under the name,
    so raise when it is a different definition from `factory` rather than
    silently run another task. A file loaded twice, or a decorator stacked on
    `@task`, is the same definition.

    Raises:
        PrerequisiteError: If `factory` is not a task, or if a different
            definition is registered under its name.
    """
    info = registry_info(factory)
    if info.type != "task":
        raise PrerequisiteError(
            f"'{info.name}' is registered as type '{info.type}', not as a task."
        )
    registered = registry_lookup("task", info.name)
    if registered is None or registered is factory:
        return info.name
    factory_def = _task_definition(factory)
    registered_def = _task_definition(registered)
    if (
        factory_def is not None
        and registered_def is not None
        and (factory_def.file_id, factory_def.qualname)
        != (registered_def.file_id, registered_def.qualname)
    ):
        raise PrerequisiteError(
            f"Task name '{info.name}' is registered by more than one task "
            f"({factory_def.file}: {factory_def.qualname} and "
            f"{registered_def.file}: {registered_def.qualname}). Tasks are "
            "looked up by name, so give each @task a unique name."
        )
    return info.name


def _has_var_keyword(factory: object) -> bool:
    """Whether a registered factory declares a variadic keyword parameter.

    A factory may name its variadic keyword parameter anything (`**extra`,
    `**config`), so pass-through checks cannot key on the literal name
    "kwargs" — ask the signature whether it takes one at all.
    """
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in inspect.signature(
            cast(Callable[..., Any], factory)
        ).parameters.values()
    )


def task_create(name: str, /, **kwargs: Any) -> Task:
    r"""Create a Task based on its registered name.

    Tasks can be a function that returns a Task or a
    class deriving from Task.

    Args:
        name (str): Name of task (Optional, defaults to object name)
        **kwargs (dict): Optional creation arguments for the task

    Returns:
        Task with registry info attribute
    """
    # match kwargs params to signature (warn if param not found)
    # (note that we always pass the 'model' param but tasks aren't
    # required to consume it, so we don't warn for 'model')
    task = registry_lookup("task", name)
    if not task:
        raise PrerequisiteError(f"Task named '{name}' not found.")
    task_info = registry_info(task)
    task_params: list[str] = task_info.metadata["params"]
    has_var_keyword = _has_var_keyword(task)
    task_args: dict[str, Any] = {}
    for param in kwargs.keys():
        if param in task_params or has_var_keyword:
            task_args[param] = kwargs[param]
        else:
            logger.warning(f"param '{param}' not used by task '{name}'")

    # create_registry_object takes creation args as a dict, so a task arg
    # named `name`/`type` cannot collide with registry_create's own
    # leading parameters on replay.
    return cast(Task, create_registry_object("task", name, task_args))


@overload
def task(func: TaskType) -> TaskType: ...


@overload
def task(
    *, name: str | None = ..., **attribs: Any
) -> Callable[[TaskType], TaskType]: ...


def task(*args: Any, name: str | None = None, **attribs: Any) -> Any:
    r"""Decorator for registering tasks.

    Args:
      *args: Function returning `Task` targeted by
        plain task decorator without attributes (e.g. `@task`)
      name (str | None):
        Optional name for task. If the decorator has no name
        argument then the name of the function
        will be used to automatically assign a name.
      **attribs: (dict[str,Any]): Additional task attributes.

    Returns:
        Task with registry attributes.
    """

    def create_task_wrapper(task_type: TaskType) -> TaskType:
        # Get the name and parameters of the task
        task_name = registry_name(task_type, name or getattr(task_type, "__name__"))
        params = list(inspect.signature(task_type).parameters.keys())

        def tag_task(task_instance: Task, *w_args: Any, **w_kwargs: Any) -> Task:
            # Tag the task with registry information
            registry_tag(
                task_type,
                task_instance,
                RegistryInfo(
                    type="task",
                    name=task_name,
                    metadata=dict(attribs=attribs, params=params),
                ),
                *w_args,
                **w_kwargs,
            )

            # a sandbox set with task_with() inside the @task body is the
            # task's own declaration, not a caller override
            if hasattr(task_instance, TASK_SANDBOX_FROM_CALLER_ATTR):
                delattr(task_instance, TASK_SANDBOX_FROM_CALLER_ATTR)

            # if its not from an installed package then it is a "local"
            # module import, so set its task file and run dir
            if get_installed_package_name(task_type) is None:
                module = inspect.getmodule(task_type)
                if module and hasattr(module, "__file__") and module.__file__:
                    file = Path(getattr(module, "__file__"))
                    setattr(task_instance, TASK_FILE_ATTR, file.as_posix())
                    setattr(task_instance, TASK_RUN_DIR_ATTR, file.parent.as_posix())
            else:
                # an installed package task keeps running in the launch
                # directory, but its sandbox config files live next to the
                # module that defines it
                module = inspect.getmodule(task_type)
                if module and hasattr(module, "__file__") and module.__file__:
                    file = Path(getattr(module, "__file__"))
                    setattr(task_instance, TASK_MODULE_DIR_ATTR, file.parent.as_posix())

            return task_instance

        def construct(*w_args: Any, **w_kwargs: Any) -> Task:
            """Build and tag the task for real. Also what materializes a placeholder."""
            # the guard makes any @task call the body makes a composition rather
            # than an eval-set entry, so it is never pruned (eval_set_pruning.py)
            with task_construction():
                task_instance = tag_task(
                    task_type(*w_args, **w_kwargs), *w_args, **w_kwargs
                )

            # extract all task parameters including defaults
            named_params = extract_named_params(task_type, True, *w_args, **w_kwargs)
            setattr(task_instance, TASK_ALL_PARAMS_ATTR, named_params)

            return task_instance

        # Create and return the wrapper function
        @wraps(task_type)
        def wrapper(*w_args: Any, **w_kwargs: Any) -> Task:
            # in a worker running a selection that does not name this task,
            # skip constructing it -- a dataset loads at construction, and a
            # worker that resolves the whole eval set to find its own one task
            # would otherwise pay for every dataset in the set. Purely an
            # optimization: it fires only on a definite mismatch, the
            # placeholder holds `construct` so the decision can be undone, and
            # the boundary filter remains the only thing that decides what
            # runs (eval_set_pruning.py)
            if prune_task_call(task_type, task_name, w_args, w_kwargs):
                # tagged exactly as a real task is, because everything between
                # here and the boundary treats it as one -- it is resolved,
                # enumerated, and counted, so `sequence` and the resolved
                # ordering are unaffected. What it lacks is a dataset, which is
                # the entire saving
                placeholder = tag_task(Task(), *w_args, **w_kwargs)
                setattr(
                    placeholder,
                    TASK_PLACEHOLDER_ATTR,
                    TaskPlaceholder(construct=construct, args=w_args, kwargs=w_kwargs),
                )
                return placeholder

            return construct(*w_args, **w_kwargs)

        set_return_annotation(wrapper, Task)

        # Register the task and return the wrapper
        return task_register(
            task=cast(TaskType, wrapper), name=task_name, attribs=attribs, params=params
        )

    if args:
        # The decorator was used without arguments: @task
        func = args[0]
        return create_task_wrapper(func)
    else:
        # The decorator was used with arguments: @task(name="foo")
        def decorator(func: TaskType) -> TaskType:
            return create_task_wrapper(func)

        return decorator


TaskSourceType = TypeVar("TaskSourceType", bound=Callable[..., TaskSource])


def task_source_register(
    task_source: TaskSourceType,
    name: str,
    attribs: dict[str, Any],
    params: list[str],
) -> TaskSourceType:
    r"""Register a task source (function that returns a `TaskSource`)."""
    registry_add(
        task_source,
        RegistryInfo(
            type="task_source",
            name=name,
            metadata=dict(attribs=attribs, params=params),
        ),
    )
    return task_source


def task_source_create(name: str, /, **kwargs: Any) -> TaskSource:
    r"""Create a `TaskSource` based on its registered name.

    Args:
        name: Name of the registered task source.
        **kwargs: Optional creation arguments (matched against the source's
            parameters; unused params warn, mirroring `task_create`).

    Returns:
        A `TaskSource` instance with registry info attached.
    """
    source = registry_lookup("task_source", name)
    if not source:
        raise PrerequisiteError(f"Task source named '{name}' not found.")
    info = registry_info(source)
    params: list[str] = info.metadata["params"]
    has_var_keyword = _has_var_keyword(source)
    args: dict[str, Any] = {}
    for param in kwargs.keys():
        if param in params or has_var_keyword:
            args[param] = kwargs[param]
        else:
            logger.warning(f"param '{param}' not used by task source '{name}'")
    return cast(TaskSource, create_registry_object("task_source", name, args))


@overload
def task_source(func: TaskSourceType) -> TaskSourceType: ...


@overload
def task_source(
    *, name: str | None = ..., **attribs: Any
) -> Callable[[TaskSourceType], TaskSourceType]: ...


def task_source(*args: Any, name: str | None = None, **attribs: Any) -> Any:
    r"""Decorator for registering task sources.

    Mirrors `@task`: registers a function that returns a `TaskSource` so it can
    be referenced and loaded by name (e.g. `eval("file.py@my_source")` or
    `inspect eval file.py@my_source -T arg=value`) and parameterized.

    Args:
      *args: Function returning `TaskSource` targeted by a plain decorator
        without attributes (e.g. `@task_source`).
      name: Optional name for the source (defaults to the function name).
      **attribs: Additional task source attributes.

    Returns:
        The registered task source wrapper.
    """

    def create_task_source_wrapper(source_type: TaskSourceType) -> TaskSourceType:
        source_name = registry_name(
            source_type, name or getattr(source_type, "__name__")
        )
        params = list(inspect.signature(source_type).parameters.keys())

        @wraps(source_type)
        def wrapper(*w_args: Any, **w_kwargs: Any) -> TaskSource:
            source_instance = source_type(*w_args, **w_kwargs)

            # tag the source with registry information
            registry_tag(
                source_type,
                source_instance,
                RegistryInfo(
                    type="task_source",
                    name=source_name,
                    metadata=dict(attribs=attribs, params=params),
                ),
                *w_args,
                **w_kwargs,
            )

            # extract all params including defaults
            named_params = extract_named_params(source_type, True, *w_args, **w_kwargs)
            setattr(source_instance, TASK_ALL_PARAMS_ATTR, named_params)

            # for a local (non-package) module, record the source file / run dir
            if get_installed_package_name(source_type) is None:
                module = inspect.getmodule(source_type)
                if module and hasattr(module, "__file__") and module.__file__:
                    file = Path(getattr(module, "__file__"))
                    setattr(source_instance, TASK_FILE_ATTR, file.as_posix())
                    setattr(source_instance, TASK_RUN_DIR_ATTR, file.parent.as_posix())

            return source_instance

        set_return_annotation(wrapper, TaskSource)

        return task_source_register(
            task_source=cast(TaskSourceType, wrapper),
            name=source_name,
            attribs=attribs,
            params=params,
        )

    if args:
        # used without arguments: @task_source
        return create_task_source_wrapper(args[0])
    else:
        # used with arguments: @task_source(name="foo")
        def decorator(func: TaskSourceType) -> TaskSourceType:
            return create_task_source_wrapper(func)

        return decorator
