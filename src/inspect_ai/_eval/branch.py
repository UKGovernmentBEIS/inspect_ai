"""Branch an eval: run one of its samples again from one of its checkpoints.

A branch is a run of the logged task (see `_eval_previous_async`) whose one
sample starts from a checkpoint the logged sample committed. The checkpoint
is checked here, before anything runs; the run's startup copy then gives the
sample that checkpoint as its latest, and the existing resume restores it.
"""

import os
from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

# eval loads what _display needs first (circular import).
from inspect_ai._eval.eval import (
    _eval_previous_async,
    _previous_task_spec,
    init_eval_display,
)

# isort: split
from inspect_ai._display.core.active import display as task_display
from inspect_ai._util._async import run_coroutine
from inspect_ai._util.asyncfiles import AsyncFilesystem, with_async_fs
from inspect_ai._util.constants import EVAL_SET_ID_FILE
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import absolute_file_path, filesystem
from inspect_ai._util.platform import platform_init
from inspect_ai.event import Event, ToolEvent
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.log import EvalBranch, EvalLog, EvalLogInfo, read_eval_log
from inspect_ai.log._file import (
    read_eval_log_async,
    read_eval_log_sample,
    read_eval_log_sample_summaries,
)
from inspect_ai.model import Model
from inspect_ai.util._checkpoint import CheckpointConfig, normalize_checkpoint
from inspect_ai.util._checkpoint._layout import (
    eval_checkpoints_dir_from_config,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._resume_copy import (
    branchable_checkpoint,
    branchable_checkpoints,
)
from inspect_ai.util._display import DisplayType

from .loader import load_tasks
from .task import Task
from .task.util import sample_id_filter


def eval_branch(
    log: str | EvalLogInfo | EvalLog,
    *,
    sample_id: str | int,
    checkpoint_id: int,
    epoch: int = 1,
    model: str | Model | None = None,
    message: str | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
    log_dir: str | None = None,
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    sandbox_cleanup: bool | None = None,
    debug_errors: bool | None = None,
    display: DisplayType | None = None,
) -> EvalLog:
    """Branch an evaluation from a checkpoint of one of its samples.

    Runs the sample again as a new eval that starts at the checkpoint
    rather than at the beginning: the sample's sandbox files, conversation,
    store and limit usage are restored to the checkpoint and the agent
    continues from there. The eval branched from is not modified, and can
    be branched any number of times. The new eval's log records the
    checkpoint it was branched from in `eval.branch`.

    The task, solver and eval configuration are those the log records.
    A sample can be branched from any checkpoint it committed while its
    agent was running, whatever the sample's outcome.

    Args:
        log: Log of the eval to branch from.
        sample_id: Id of the sample to branch.
        checkpoint_id: Checkpoint of the sample to start from.
        epoch: Epoch of the sample to branch.
        model: Model to continue with (defaults to the model of the eval
            branched from).
        message: User message to add to the conversation at the branch point.
        checkpoint: Checkpoint configuration for the branch (defaults to
            checkpointing with the default trigger). The log does not record
            the configuration of the eval branched from: one given to
            `eval()` rather than declared by the task must be given again
            here, with the same storage location, sandbox paths and
            snapshot strategies.
        log_dir: Output path for logging results (defaults to file log in
            ./logs directory).
        log_level: Level for logging to the console: "debug", "http",
            "sandbox", "info", "warning", "error", "critical", or "notset"
            (defaults to "warning")
        log_level_transcript: Level for logging to the log file (defaults
            to "info")
        sandbox_cleanup: Cleanup sandbox environments after task completes
            (defaults to True)
        debug_errors: Raise task errors (rather than logging them) so they
            can be debugged (defaults to False).
        display: Task display type (defaults to "full").

    Returns:
        Log of the branch.
    """
    # standard platform init for top level entry points
    platform_init()
    init_eval_display(display, None, None, None)

    async def run_task_app() -> EvalLog:
        return await eval_branch_async(
            log,
            sample_id=sample_id,
            checkpoint_id=checkpoint_id,
            epoch=epoch,
            model=model,
            message=message,
            checkpoint=checkpoint,
            log_dir=log_dir,
            log_level=log_level,
            log_level_transcript=log_level_transcript,
            sandbox_cleanup=sandbox_cleanup,
            debug_errors=debug_errors,
        )

    return task_display().run_task_app(with_async_fs(run_task_app))


async def eval_branch_async(
    log: str | EvalLogInfo | EvalLog,
    *,
    sample_id: str | int,
    checkpoint_id: int,
    epoch: int = 1,
    model: str | Model | None = None,
    message: str | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
    log_dir: str | None = None,
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    sandbox_cleanup: bool | None = None,
    debug_errors: bool | None = None,
) -> EvalLog:
    """Branch an evaluation from a checkpoint of one of its samples.

    See `eval_branch` for the behavior and the arguments.
    """
    eval_log = (
        log
        if isinstance(log, EvalLog)
        else await read_eval_log_async(
            log.name if isinstance(log, EvalLogInfo) else log, header_only=True
        )
    )
    checkpoint_config = _branch_checkpoint(checkpoint)

    # fail before any sandbox starts when the checkpoint cannot be branched
    task = _branch_task(eval_log)
    checkpoints_dir = _branch_checkpoints_dir(eval_log, task, checkpoint_config)
    sample_id = _branch_sample_id(task, sample_id)
    # the caller may not have opened one (eval_branch does)
    async with AsyncFilesystem():
        await branchable_checkpoint(
            sample_checkpoints_dir(checkpoints_dir, sample_id, epoch), checkpoint_id
        )
    _check_branch_log_dir(log_dir or os.environ.get("INSPECT_LOG_DIR", "./logs"))

    return await _eval_previous_async(
        eval_log,
        task=task,
        branch=EvalBranch(
            log=absolute_file_path(eval_log.location),
            eval_id=eval_log.eval.eval_id,
            sample_id=sample_id,
            epoch=epoch,
            checkpoint_id=checkpoint_id,
            message=message,
        ),
        model=model,
        checkpoint=checkpoint_config,
        log_dir=log_dir,
        log_level=log_level,
        log_level_transcript=log_level_transcript,
        sandbox_cleanup=sandbox_cleanup,
        debug_errors=debug_errors,
    )


@dataclass(frozen=True)
class BranchPoint:
    """A checkpoint of a logged sample that a branch can start from."""

    sample_id: str | int
    epoch: int
    checkpoint_id: int
    created_at: datetime
    tool_calls: list[str]
    """The tool calls the checkpoint followed, each shortened to a line."""


def branch_points(
    log_file: str,
    sample_id: str | None = None,
    epoch: int | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
) -> list[BranchPoint]:
    """The checkpoints of a log's samples that a branch can start from.

    Raises:
        PrerequisiteError: there are none, for example because `checkpoint`
            does not name where the eval kept its checkpoints.
    """
    eval_log = read_eval_log(log_file, header_only=True)
    checkpoints_dir = _branch_checkpoints_dir(
        eval_log, _branch_task(eval_log), _branch_checkpoint(checkpoint)
    )
    selected = sample_id_filter(sample_id).matches if sample_id is not None else None
    samples = [
        (summary.id, summary.epoch)
        for summary in read_eval_log_sample_summaries(log_file)
        if (selected is None or selected(summary.id))
        and (epoch is None or summary.epoch == epoch)
    ]

    async def scan() -> list[BranchPoint]:
        points: list[BranchPoint] = []
        for id, e in samples:
            sample = read_eval_log_sample(log_file, id, e, resolve_attachments=True)
            tool_calls = _checkpoint_tool_calls(sample.events)
            sample_dir = sample_checkpoints_dir(checkpoints_dir, id, e)
            for c in await branchable_checkpoints(sample_dir):
                points.append(
                    BranchPoint(
                        id,
                        e,
                        c.checkpoint_id,
                        c.created_at,
                        tool_calls.get(c.checkpoint_id, []),
                    )
                )
        return points

    points = run_coroutine(with_async_fs(scan)())
    if not points:
        raise PrerequisiteError(
            f"No checkpoints a branch can start from in {checkpoints_dir}. The log "
            "does not record the eval's checkpoint configuration: pass the same "
            "checkpoint configuration the eval ran with."
        )
    return points


_TOOL_CALL_WIDTH = 70


def _checkpoint_tool_calls(events: Sequence[Event]) -> dict[int, list[str]]:
    """The tool calls each checkpoint followed, by checkpoint id.

    A checkpoint's calls are those made since the checkpoint before it, each
    summarised as the tool name and its first argument, shortened to a line.
    """
    calls: dict[int, list[str]] = {}
    pending: list[str] = []
    for event in events:
        if isinstance(event, ToolEvent):
            argument = next(iter(event.arguments.values()), "")
            text = " ".join(str(argument).split())
            if len(text) > _TOOL_CALL_WIDTH:
                text = text[: _TOOL_CALL_WIDTH - 1] + "…"
            pending.append(f"{event.function}: {text}" if text else event.function)
        elif isinstance(event, CheckpointEvent):
            calls[event.checkpoint_id] = pending
            pending = []
    return calls


def _branch_checkpoint(
    checkpoint: CheckpointConfig | bool | None,
) -> CheckpointConfig | None:
    """A branch's checkpoint configuration: on, with defaults, unless given."""
    return normalize_checkpoint(True if checkpoint is None else checkpoint)


def _branch_task(eval_log: EvalLog) -> Task:
    """The task a log records, loaded with the arguments it was run with."""
    return load_tasks(
        [_previous_task_spec(eval_log)], dict(eval_log.eval.task_args_passed)
    )[0]


def _branch_checkpoints_dir(
    eval_log: EvalLog, task: Task, checkpoint: CheckpointConfig | None
) -> str:
    """Where the eval a log records keeps its checkpoints.

    The task's checkpoint configuration and `checkpoint` (the configuration
    given to the eval, which the log does not record) together decide it.
    """
    checkpoints_dir = eval_checkpoints_dir_from_config(
        eval_log.location, task.checkpoint, checkpoint
    )
    if checkpoints_dir is None:
        raise PrerequisiteError(
            "A branch resumes from a checkpoint, so task "
            f"'{task.name}' cannot run as one with checkpointing disabled."
        )
    return checkpoints_dir


def _branch_sample_id(task: Task, sample_id: str | int) -> str | int:
    """The id of the one sample in the task's dataset that `sample_id` selects.

    A branch records and restores by the dataset's own id, so `5` and `"05"`
    name the same sample, as they do for `eval(sample_id=...)`.
    """
    matches = sample_id_filter(sample_id).matches
    ids = [sample.id for sample in task.dataset if matches(sample.id)]
    if len(ids) != 1 or ids[0] is None:
        raise PrerequisiteError(
            f"Sample id {sample_id!r} selects {len(ids)} samples of task "
            f"'{task.name}'; a branch needs exactly one."
        )
    return ids[0]


def _check_branch_log_dir(log_dir: str) -> None:
    """Refuse to write a branch's log into an eval set's log directory.

    An eval set reads each log in its directory as an attempt of one of its
    tasks, and a branch runs one sample of the task its log names.
    """
    fs = filesystem(log_dir)
    if fs.exists(f"{log_dir}{fs.sep}{EVAL_SET_ID_FILE}"):
        raise PrerequisiteError(
            f"'{log_dir}' is the log directory of an eval set, which would take "
            "a branch's log for a run of the task. Write the branch's log to "
            "another directory with log_dir."
        )
