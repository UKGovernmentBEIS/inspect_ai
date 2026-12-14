from logging import getLogger
from typing import Literal, NamedTuple, TypeAlias

from inspect_ai._util.log_layout import merged_log_for_shard
from inspect_ai.log._formats._common import resolve_output_dir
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
    models: list[str],
) -> LogConvert | None:
    """Check a run's `log_convert` options before any task runs.

    Returns `None` when there is nothing to convert, including for a shard run
    (a `log_dir` of `<name>.shards/<k>/`), whose logs cover only their own
    samples: it gets one warning here and no output.

    Raises:
        ValueError: As for `check_log_convert()`, or an `eee` target has no
            developer for one of `models` (the run's model names).
    """
    output_dir = check_log_convert(log_convert, log_convert_dir, log_samples)
    if not log_convert or output_dir is None:
        return None
    eee_targets = [t for t in log_convert if isinstance(t, EEEOptions)]
    if eee_targets:
        from inspect_ai.log._formats._eee_mapping import model_identity

        for target in eee_targets:
            for model in models:
                model_identity(model, target.model_developer)
    if merged_log_for_shard(f"{log_dir.rstrip('/')}/log") is not None:
        logger.warning(
            f"Not converting logs: '{log_dir}' is a shard directory, and a shard "
            "log covers only its own samples. Convert the merged log after "
            "'inspect log merge-shards'."
        )
        return None
    return LogConvert(targets=list(log_convert), output_dir=output_dir)


def check_log_convert(
    log_convert: list[LogConvertTarget] | None,
    log_convert_dir: str | None,
    log_samples: bool | None,
) -> str | None:
    """Check `log_convert` options; return the resolved `log_convert_dir`.

    Raises:
        ValueError: `log_convert` and `log_convert_dir` are not given together,
            `log_convert_dir` is inside a `<name>.shards/` directory, a target
            is unknown, or `atif` is asked for when the log will hold no
            samples (`log_samples=False`).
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
    return resolve_output_dir(log_convert_dir)


async def convert_task_log(log: EvalLog, log_convert: LogConvert) -> None:
    """Convert a task's final log to each target, when the task has ended.

    Converts only a written `success` log; other logs get a warning. A
    conversion error, or an output file that exists, gives a warning: it never
    changes the log or the run. Cancellation is not caught.
    """
    if log.status != "success" or not log.location:
        logger.warning(
            f"Not converting log {log.location or '(not written)'}: its status is "
            f"'{log.status}', and log_convert converts only a 'success' log. "
            "Convert it with 'inspect log convert'."
        )
        return
    for target in log_convert.targets:
        name = "atif" if target == "atif" else "eee"
        try:
            if target == "atif":
                await write_atif_async(log.location, log_convert.output_dir)
            else:
                await write_eee_async(log.location, log_convert.output_dir, target)
        except Exception as ex:
            logger.warning(f"Could not convert log {log.location} to {name}: {ex}")
