import os
import reprlib
from copy import deepcopy
from fnmatch import fnmatch
from logging import getLogger
from typing import Callable, Iterable, NamedTuple, cast

from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.logger import warn_once
from inspect_ai._util.path import cwd_relative_path
from inspect_ai.dataset import Sample
from inspect_ai.dataset._dataset import Dataset
from inspect_ai.dataset._util import normalise_sample_id
from inspect_ai.model import ChatMessage, ChatMessageUser

from ..task import Task
from .constants import (
    TASK_FILE_ATTR,
    TASK_MODULE_DIR_ATTR,
    TASK_RUN_DIR_ATTR,
    TASK_SANDBOX_FROM_CALLER_ATTR,
)

logger = getLogger(__name__)


def sample_messages(sample: Sample) -> list[ChatMessage]:
    if isinstance(sample.input, str):
        return [ChatMessageUser(content=sample.input, source="input")]
    else:
        messages = deepcopy(sample.input)
        for message in messages:
            message.source = "input"
        return messages


def task_run_dir(task: Task, default: str | None = None) -> str:
    """The directory of the file the task was loaded from.

    Args:
       task: The task.
       default: Directory for a task not loaded from a file (the current
          working directory when omitted).
    """
    return getattr(
        task, TASK_RUN_DIR_ATTR, default if default is not None else os.getcwd()
    )


def task_sandbox_dir(task: Task, default: str | None = None) -> str:
    """The directory that relative sandbox config paths resolve against.

    This is the task's run dir when it has one. A task from an installed
    package has no run dir (it runs in the launch directory), so its sandbox
    configs resolve against the directory of the module that defines it.
    Otherwise the fallback is used.

    Args:
       task: The task.
       default: Fallback directory for a task with neither a run dir nor a
          module dir (the current working directory when omitted).
    """
    run_dir = getattr(task, TASK_RUN_DIR_ATTR, None)
    if run_dir is not None:
        return cast(str, run_dir)
    return getattr(
        task, TASK_MODULE_DIR_ATTR, default if default is not None else os.getcwd()
    )


def task_declared_sandbox_dir(task: Task, default: str | None = None) -> str:
    """The directory that relative paths in `Task.sandbox` resolve against.

    A sandbox the task declares itself resolves like its other sandbox
    configs (see `task_sandbox_dir()`). A sandbox a caller set with
    `task_with()` resolves against the task's run dir, which for a task
    from an installed package is the launch directory.

    Args:
       task: The task.
       default: Fallback directory (the current working directory when
          omitted).
    """
    if getattr(task, TASK_SANDBOX_FROM_CALLER_ATTR, False):
        return task_run_dir(task, default)
    return task_sandbox_dir(task, default)


def task_file(task: Task, relative: bool = False) -> str | None:
    file = cast(str | None, getattr(task, TASK_FILE_ATTR, None))
    if file:
        if relative:
            return cwd_relative_path(file)
        else:
            return file
    else:
        return None


class SampleIdMatcher(NamedTuple):
    """A `--sample-id` filter: the predicate plus its normalised patterns."""

    matches: Callable[[str | int | None], bool]
    patterns: list[str]


def sample_id_filter(
    sample_id: str | int | list[str] | list[int] | list[str | int],
) -> SampleIdMatcher:
    """Predicate matching a sample id against `sample_id` patterns.

    Globs match the visible string form of an id. Exact selectors retain
    numeric normalisation, so 5, "5" and "05" match the same ids. An id equal to
    a selector matches it literally before the selector is read as a glob, so
    ids containing `[`/`?` stay selectable. Normalised patterns accompany the
    predicate for diagnostics; callers should report the selector as typed.
    """
    sample_ids = sample_id if isinstance(sample_id, list) else [sample_id]
    patterns = [normalise_sample_id(id) for id in sample_ids]

    def matches(id: str | int | None) -> bool:
        for pat in patterns:
            if normalise_sample_id(id) == pat:
                return True
            if any(char in pat for char in "*?["):
                if fnmatch(str(id), pat):
                    return True
            elif fnmatch(normalise_sample_id(id), pat):
                return True
        return False

    return SampleIdMatcher(matches, patterns)


def resolve_task_sample_ids(
    task: str,
    sample_id: str | int | list[str] | list[int] | list[str | int] | None,
    task_names: Iterable[str] | None = None,
) -> str | int | list[str] | list[int] | list[str | int] | None:
    """Narrow `sample_id` to the selectors that apply to `task`.

    A `<task>:<id>` selector scopes an id to one task (`alpha:one,beta:two`
    runs one sample of each): the prefix is stripped for that task and the
    selector is dropped for every other. A prefix counts as a task selector
    only when it names a task in the run; otherwise the colon is part of the
    id, so namespaced ids such as `user:cybergym/arvo_6008` pass through
    whole. An id that both names a task in the run and is a literal dataset
    id is read as a selector.

    Args:
        task: Name of the task being resolved for.
        sample_id: The requested sample id(s).
        task_names: Names of every task in the run. `None` means only
            `task` itself is known, so only its own prefix is a selector.

    Returns:
        The ids for `task`; `[]` when every selector named another task
        (`slice_dataset` then selects nothing).
    """
    names = {name.lower() for name in task_names or []} | {task.lower()}

    def collect_for_task(sample: str | int) -> str | int | None:
        if isinstance(sample, str):
            scoped = sample.split(":", maxsplit=1)
            if len(scoped) > 1 and scoped[0].lower() in names:
                if scoped[0].lower() == task.lower():
                    return scoped[1]
                else:
                    return None
            else:
                return sample
        else:
            return sample

    if sample_id is not None:
        if isinstance(sample_id, list):
            ids: list[int | str] = []
            for id in sample_id:
                collect = collect_for_task(id)
                if collect is not None:
                    ids.append(collect)
            return ids

        else:
            collect = collect_for_task(sample_id)
            if collect is not None:
                return collect
            else:
                return []

    else:
        return sample_id


def sample_limit_count(limit: int | tuple[int, int] | None) -> int | None:
    """Number of samples a `limit` option selects (the size of its slice)."""
    if limit is None:
        return None
    return max(0, limit[1] - limit[0]) if isinstance(limit, tuple) else limit


def slice_dataset(
    dataset: Dataset,
    limit: int | tuple[int, int] | None,
    sample_id: str | int | list[str] | list[int] | list[str | int] | None,
    dynamic: bool = False,
) -> Dataset:
    """Apply `--limit` / `--sample-id` to a dataset.

    Args:
        dataset: Dataset to slice.
        limit: Count or `(start, stop)` positional range of samples to select.
        sample_id: Sample id pattern(s) to filter by (exclusive with `limit`).
        dynamic: The dataset is a `SampleSource` seed, not the complete sample
            set — samples matching a requested id may be produced while the
            task runs, so unmatched `sample_id` entries neither warn nor error
            (the filter still applies to the seed; the task's dispatcher
            applies it to produced samples).

    An empty `sample_id` list selects nothing: it is what
    `resolve_task_sample_ids` yields for a task none of the `task:id`
    selectors named, and that task runs no samples rather than failing on a
    filter that cannot match.
    """
    if isinstance(sample_id, list) and len(sample_id) == 0:
        return dataset[0:0]

    if sample_id is not None:
        matcher = sample_id_filter(sample_id)

        # validate all the sample ids and warn if they aren't in the dataset
        selectors = sample_id if isinstance(sample_id, list) else [sample_id]
        if not dynamic:
            for selector in selectors:
                selector_matcher = sample_id_filter(selector)
                if not any(selector_matcher.matches(sample.id) for sample in dataset):
                    warn_once(
                        logger,
                        f"sample id '{selector}' not found in dataset '{dataset.name}'.",
                    )

        # filter the dataset
        filtered = dataset.filter(lambda sample: matcher.matches(sample.id))

        # raise error if we got no hits
        if len(filtered) == 0 and not dynamic:
            filter = ",".join([str(selector) for selector in selectors])
            all_sample_ids_raw = [sample.id for sample in dataset]
            r = reprlib.Repr()
            r.maxlist = 8
            raise PrerequisiteError(
                f"No matches in dataset '{dataset.name}' for sample_id filter '{filter}'\n({dataset.name} ids: {r.repr(all_sample_ids_raw)})"
            )

        return filtered
    else:
        dataset_limit = (
            slice(0, len(dataset))
            if limit is None
            else (slice(*limit) if isinstance(limit, tuple) else slice(0, limit))
        )
        return dataset[dataset_limit]


def split_spec(spec: str) -> tuple[str, str | None]:
    parts = spec.rsplit("@", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    else:
        return spec, None
