import os
from logging import getLogger
from typing import Literal, NamedTuple, TypeAlias

import anyio

from inspect_ai._util._async import unwrap_exception_group
from inspect_ai._util.file import url_protocol
from inspect_ai._util.log_layout import merged_log_for_shard
from inspect_ai.log._formats.atif import write_atif_async
from inspect_ai.log._formats.eee import EEEOptions, write_eee_async
from inspect_ai.log._log import EvalLog

logger = getLogger(__name__)

LogConvertTarget: TypeAlias = Literal["atif"] | EEEOptions
"""A target of `log_convert`: `"atif"` or the `EEEOptions` of the `eee` target."""


class LogConvert(NamedTuple):
    """The resolved `log_convert` and `log_convert_dir` of a run."""

    targets: list[LogConvertTarget]
    output_dir: str


def resolve_log_convert(
    log_convert: list[LogConvertTarget] | None,
    log_convert_dir: str | None,
    log_dir: str,
    log_samples: bool | None,
) -> LogConvert | None:
    """Check a run's `log_convert` options before any task runs.

    Returns `None` when there is nothing to convert, including for a shard run
    (a `log_dir` of `<name>.shards/<k>/`), whose logs cover only their own
    samples: it gets one warning here and no output.

    A local `log_convert_dir` is made absolute here. No filesystem is opened:
    a destination that cannot be used gives a warning when each task converts
    (see `convert_task_log()`), not an error before the run.

    Raises:
        ValueError: `log_convert` and `log_convert_dir` are not given together,
            a target is unknown, or `atif` is asked for when the log will hold
            no samples (`log_samples=False`).
    """
    if not log_convert:
        if log_convert_dir is not None:
            raise ValueError("log_convert_dir was given without log_convert.")
        return None
    if log_convert_dir is None:
        raise ValueError("log_convert requires log_convert_dir.")
    for target in log_convert:
        if target != "atif" and not isinstance(target, EEEOptions):
            raise ValueError(
                f"Unknown log_convert target {target!r}: use 'atif' or EEEOptions "
                "(the 'eee' target)."
            )
    if "atif" in log_convert and log_samples is False:
        raise ValueError(
            "log_convert 'atif' needs the log's samples, and log_samples is False."
        )
    if merged_log_for_shard(f"{log_dir.rstrip('/')}/log") is not None:
        logger.warning(
            f"Not converting logs: '{log_dir}' is a shard directory, and a shard "
            "log covers only its own samples. Convert the merged log after "
            "'inspect log merge-shards'."
        )
        return None
    return LogConvert(
        targets=list(log_convert),
        output_dir=log_convert_dir
        if url_protocol(log_convert_dir)
        else os.path.abspath(os.path.expanduser(log_convert_dir)),
    )


async def convert_task_log(log: EvalLog, log_convert: LogConvert) -> None:
    """Convert a task's final log to each target, when the task has ended.

    Converts only a written `success` log; other logs get a warning. A
    conversion error, or an output file that exists, gives a warning: it never
    changes the log or the run. A cancellation of the run propagates; one that
    only the conversion raised gives a warning (see `_convert_target()`).
    """
    if log.status != "success" or not log.location:
        logger.warning(
            f"Not converting log {log.location or '(not written)'}: its status is "
            f"'{log.status}', and log_convert converts only a task's final "
            "'success' log."
        )
        return
    for target in log_convert.targets:
        if not await _convert_target(log.location, target, log_convert.output_dir):
            logger.warning(
                f"Conversion of log {log.location} to {_target_name(target)} "
                "was cancelled."
            )


async def _convert_target(
    location: str, target: LogConvertTarget, output_dir: str
) -> bool:
    """Convert a log to `target` in a child task: `False` if it was cancelled.

    A cancellation that no cancellation of the run caused would otherwise
    reach the dispatcher's task screen, which absorbs it and ends the run (as
    `_next_tasks()` in `run.py` guards against). A cancellation of the run
    still propagates when the task group exits.
    """
    returned = False

    async def convert() -> None:
        nonlocal returned
        try:
            if target == "atif":
                await write_atif_async(location, output_dir)
            else:
                await write_eee_async(location, output_dir, target)
        except Exception as ex:
            logger.warning(
                f"Could not convert log {location} to {_target_name(target)}: {ex}"
            )
        returned = True

    async with unwrap_exception_group(), anyio.create_task_group() as tg:
        tg.start_soon(convert)
    return returned


def _target_name(target: LogConvertTarget) -> str:
    return "atif" if target == "atif" else "eee"
