"""Public API for eval log recovery."""

import logging
import os
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Iterator, Literal

import anyio

from inspect_ai._util._async import run_coroutine
from inspect_ai._util.asyncfiles import (
    AsyncFilesystem,
    is_s3_filename,
    s3_bucket_and_key,
)
from inspect_ai._util.dateutil import datetime_from_iso_format_safe
from inspect_ai._util.file import dirname, filesystem
from inspect_ai._util.registry import DisallowedRegistryArg, RegistryNameNotFound
from inspect_ai.log._edit import LogUpdate
from inspect_ai.log._file import (
    EvalLogInfo,
    list_eval_logs_async,
    read_eval_log_async,
)
from inspect_ai.log._log import EvalLog, EvalSample, EvalSampleSummary
from inspect_ai.log._metric import LogMetrics, resolve_log_metrics
from inspect_ai.log._recorders.buffer.filestore import SampleBufferFilestore
from inspect_ai.log._recorders.eval import _sample_filename

from ._buffer import (
    BufferRecoveryData,
    live_buffer_db_exists,
    read_buffer_recovery_data,
)
from ._read import CrashedEvalLog, read_crashed_eval_log
from ._reconstruct import IncompleteAction, reconstruct_eval_sample
from ._write import (
    RecoveryStats,
    default_output_path,
    expected_samples,
    write_recovered_eval_log,
)

logger = logging.getLogger(__name__)

RECOVER_REDUCER_ADVICE = (
    "Nothing was written; the crashed log and its buffer are unchanged. To "
    "recover it without results instead, pass trust_log=True (inspect log "
    "recover: --trust-log); this imports the log's task file and runs its "
    "code, so do it only for logs you trust."
)


class RecoveryNotAvailable(Exception):
    """Recovery data is not available for the given log.

    Raised when there is nothing to recover — the log is already complete,
    or no sample buffer exists (and `allow_no_buffer` is not set). This is a
    normal condition, not an error. Opportunistic callers should catch this
    silently.
    """


class RecoveryThresholdExceeded(Exception):
    """More samples were in progress at crash than `incomplete_max` allows.

    Raised before any recovery output is written, so the log remains
    recoverable exactly as it was. A large in-progress set usually signals a
    systemic failure (e.g. a provider outage) rather than a stalled tail, so
    resolving it per the disposition would silently complete an eval whose
    samples should re-run. Callers that recover opportunistically
    (`eval_retry` / `eval_set`) catch this and fall back to the default
    `"retry"` disposition.
    """


def resolve_incomplete_max(
    incomplete_action: IncompleteAction, incomplete_max: int | float | None
) -> int | float | None:
    """Validate `incomplete_max`, dropping (with a warning) one that cannot apply.

    A negative threshold is rejected: it can never be satisfied, so every
    resolving recovery would refuse (or silently fall back to retry) with no
    hint that the value was the cause. `0` is valid and means "resolve only
    when nothing was in progress".

    The guard only governs a resolving disposition; under `"retry"` nothing is
    resolved, so a threshold is inert. Warn rather than fail so a threshold
    baked into the environment as standing policy (`INSPECT_EVAL_INCOMPLETE_MAX`)
    does not break runs that keep the default disposition, and return `None` so
    callers can forward the result without warning a second time downstream.

    Raises:
        ValueError: `incomplete_max` is negative.
    """
    if incomplete_max is not None and incomplete_max < 0:
        raise ValueError(
            f"incomplete_max must be >= 0 (a count if >= 1, or a proportion of "
            f"expected samples if strictly less than 1), got {incomplete_max}."
        )
    if incomplete_action == "retry" and incomplete_max is not None:
        logger.warning(
            f"incomplete_max={incomplete_max} has no effect with "
            "incomplete_action='retry': the threshold only guards a resolving "
            "disposition (e.g. incomplete_action='error')."
        )
        return None
    return incomplete_max


@dataclass
class RecoverableEvalLog:
    """A crashed eval log that can be recovered."""

    log: EvalLogInfo
    """File info and task identifiers."""

    flushed_samples: int
    """Number of samples already flushed to the .eval file."""

    completed_samples: int
    """Number of completed (scored) samples in the buffer DB."""

    in_progress_samples: int
    """Number of in-progress (unscored) samples in the buffer DB."""

    total_samples: int
    """Total expected samples (selected dataset samples * epochs)."""

    source: str = "database"
    """Recovery data source: "database" or "filestore"."""


def recover_eval_log(
    log: str,
    output: str | None = None,
    overwrite: bool = False,
    cleanup: bool | Literal["finalized"] = True,
    no_events: bool = False,
    incomplete_action: IncompleteAction = "retry",
    incomplete_max: int | float | None = None,
    _stats: RecoveryStats | None = None,
    *,
    trust_log: bool = False,
    untrusted_metrics: Literal["raise", "warn"] = "raise",
    allow_no_buffer: bool = False,
    status: Literal["error", "cancelled"] = "error",
    error_message: str | None = None,
    completed_at: datetime | None = None,
    log_update: LogUpdate | None = None,
) -> EvalLog:
    """Recover a crashed eval log.

    Combines flushed samples from the .eval file with unflushed samples
    from the sample buffer database to produce a recovered log file.

    A log whose header.json still has status "started" (e.g. a crashed log
    edited with `edit_eval_log()`) is recoverable too; its `log_updates` and
    `invalidated` carry over to the recovered log.

    Args:
        log: Path to the crashed .eval file.
        output: Output path (default: <name>-recovered.eval alongside original).
        overwrite: Write the recovered log to the same path as the input,
            replacing the crashed log in-place.
        cleanup: Remove the buffer DB after recovery. `"finalized"` removes it
            only when the recovered log finalizes with `status="success"`: for
            callers that keep the buffer as a safety net while resolved
            samples re-run, a finalized recovery is the final log and nothing
            re-runs, so the buffer would otherwise linger until the multi-day
            startup sweep.
        no_events: Exclude event transcript from recovered samples.
        incomplete_action: Disposition for samples that were in progress at
            crash. `"retry"` (default) marks them as cancelled errors that a
            later retry re-runs; `"error"` resolves them as operator
            terminations, and when every expected sample is then final the
            recovered log is finalized with `status="success"` (nothing will
            retry it).
        incomplete_max: Safety threshold for `incomplete_action="error"`
            (count if >= 1, or proportion of expected samples if strictly
            less than 1, so `1.0` means one sample, not 100%): raise
            `RecoveryThresholdExceeded` — before writing anything — when more
            than this many samples are in progress. `None` = no guard. Has no
            effect (a warning is logged) with `incomplete_action="retry"`.
        trust_log: Import the log's task file for metrics that are not
            registered, and rebuild metric options that hold models or other
            registry objects. This runs the task file's code, so pass it only
            for logs you trust. Metrics that still cannot be rebuilt are
            then skipped with a warning (the log is recovered without
            results).
        untrusted_metrics: What to do, without `trust_log`, when a metric or
            epoch reducer is not registered or metric options name a model or
            other registry object. `"raise"` (default) refuses before
            anything is written; `"warn"` recovers the log without results,
            with a warning.
        allow_no_buffer: When no sample buffer exists for the log, recover it
            from its flushed samples alone instead of raising
            `RecoveryNotAvailable`. Pass it only for a log whose run you
            know has ended: a run on this host is detected by its buffer
            database, but a run elsewhere leaves no local trace. Refused when
            the file it writes (`output`, or `<name>-recovered.eval`) is
            already a finished log, which may be an earlier recovery from a
            buffer since removed; the partial log of an interrupted recovery
            is replaced, with any buffer samples it holds. Without a buffer
            no sample is known to be in progress, so `incomplete_max` never
            refuses and `incomplete_action="error"` judges completeness from
            the flushed records alone, including those a retry inherited
            from the attempt before it.
        status: Status of the recovered log unless `incomplete_action="error"`
            finalizes it with `status="success"`.
        error_message: Message of the recovered log's `EvalError` with
            `status="error"` (default: "Eval recovered from crash"). A given
            message has an empty traceback. Not accepted with
            `status="cancelled"`: a cancelled log has no error.
        completed_at: Completion time recorded in `stats.completed_at`
            (default: now).
        log_update: Appended to the recovered log's `log_updates`, e.g. to
            record who recovered it and why.

    Returns:
        The recovered EvalLog.

    Raises:
        RecoveryNotAvailable: There is nothing to recover.
        RecoveryThresholdExceeded: More samples were in progress than
            `incomplete_max` allows.
        ValueError: `incomplete_max` is negative, or `error_message` is given
            with `status="cancelled"`.
        LookupError: Without `trust_log` (and with `untrusted_metrics="raise"`),
            a metric or epoch reducer is not registered. Raised before anything
            is written.
        DisallowedRegistryArg: Without `trust_log` (and with
            `untrusted_metrics="raise"`), metric options name a model or a
            non-metric registry object (a `ValueError`). Raised before
            anything is written.
        ZipCrcError: A member of the crashed log does not match its CRC-32
            (a `ValueError`). Part of the output may be written by then.
    """
    return run_coroutine(
        recover_eval_log_async(
            log,
            output=output,
            overwrite=overwrite,
            cleanup=cleanup,
            no_events=no_events,
            incomplete_action=incomplete_action,
            incomplete_max=incomplete_max,
            trust_log=trust_log,
            _stats=_stats,
            untrusted_metrics=untrusted_metrics,
            allow_no_buffer=allow_no_buffer,
            status=status,
            error_message=error_message,
            completed_at=completed_at,
            log_update=log_update,
        )
    )


async def recover_eval_log_async(
    log: str,
    output: str | None = None,
    overwrite: bool = False,
    cleanup: bool | Literal["finalized"] = True,
    _db_dir: str | Path | None = None,
    no_events: bool = False,
    incomplete_action: IncompleteAction = "retry",
    incomplete_max: int | float | None = None,
    _stats: RecoveryStats | None = None,
    *,
    trust_log: bool = False,
    untrusted_metrics: Literal["raise", "warn"] = "raise",
    allow_no_buffer: bool = False,
    status: Literal["error", "cancelled"] = "error",
    error_message: str | None = None,
    completed_at: datetime | None = None,
    log_update: LogUpdate | None = None,
) -> EvalLog:
    """Async implementation of recover_eval_log."""
    incomplete_max = resolve_incomplete_max(incomplete_action, incomplete_max)
    if status == "cancelled" and error_message is not None:
        raise ValueError(
            "error_message requires status='error': a cancelled log has no error."
        )

    # Step 1: Read the crashed .eval file metadata
    try:
        crashed = await read_crashed_eval_log(log)
    except ValueError as ex:
        raise RecoveryNotAvailable(f"Log is not recoverable: {log}: {ex}") from ex

    # Resolve output paths. When overwriting, write to a temp sibling path
    # first to avoid corrupting the source file (which is read during
    # recovery), then move to the final path after successful write.
    if overwrite:
        final_output = log
        write_output = default_output_path(log)
    else:
        final_output = None
        write_output = output or default_output_path(log)

    # for s3:// the recorder drops a key's leading slashes and s3fs keeps them,
    # so with `#` or `?` in the key the two would write and read different
    # objects (s3a:// goes through s3fs alone)
    for url in (log, write_output):
        if (
            is_s3_filename(url)
            and filesystem(url).fs.split_path(url)[1].startswith("/")
            and ("#" in url or "?" in url)
        ):
            raise RecoveryNotAvailable(
                f"{url} cannot be recovered: an S3 key with a leading slash "
                "and '#' or '?' is not supported."
            )

    # Guard: if a successful log for this task already exists in the
    # output directory, recovery would create a newer file that interferes
    # with eval set state (mtime-based log selection). This naturally
    # allows automatic recovery (eval_retry/eval_set) since they recover
    # crashed logs before a successful retry exists.
    output_dir = dirname(write_output)
    task_id = crashed.eval.task_id
    existing = await list_eval_logs_async(
        log_dir=output_dir,
        filter=lambda log_header: (
            log_header.status == "success" and log_header.eval.task_id == task_id
        ),
        recursive=False,
    )
    if existing:
        raise RecoveryNotAvailable(
            f"A successful log for task '{crashed.eval.task}' already "
            f"exists in {output_dir}. Use output= to write the recovered "
            f"file to a different location."
        )

    # Step 2: Read buffer DB metadata (lightweight — just summaries)
    recovery_data = read_buffer_recovery_data(log, db_dir=_db_dir)
    if recovery_data is None:
        if not allow_no_buffer:
            raise RecoveryNotAvailable(f"No sample buffer database found for {log}")
        if live_buffer_db_exists(log, db_dir=_db_dir):
            raise RecoveryNotAvailable(f"The eval for {log} is still running")
        # a finished log here may be an earlier recovery from a buffer since
        # removed; an interrupted recovery's partial log reads as "started"
        async with AsyncFilesystem() as afs:
            output_exists = await afs.exists(write_output)
        if output_exists:
            existing_output = await read_eval_log_async(
                write_output, header_only=True, format="eval"
            )
            if existing_output.status != "started":
                raise RecoveryNotAvailable(
                    f"No sample buffer found for {log} and {write_output} is "
                    "already a finished log: not replacing it with a recovery "
                    "from flushed samples alone. Remove it to recover again."
                )
        recovery_data = BufferRecoveryData()

    # Derive flushed sample keys for deduplication against buffer DB: the
    # log's record is authoritative for a key unless the buffer holds a newer
    # entry for it (see _superseded_by_buffer)
    flushed_keys = set(crashed.sample_entries) - _superseded_by_buffer(
        crashed, recovery_data
    )

    # Guard: refuse a resolving disposition when more samples are in progress
    # than incomplete_max allows (checked before anything is written)
    if incomplete_action != "retry" and incomplete_max is not None:
        unresolved = [
            summary
            for summary in recovery_data.in_progress
            if _sample_filename(summary.id, summary.epoch) not in flushed_keys
        ]
        threshold = (
            incomplete_max
            if incomplete_max >= 1
            else incomplete_max * expected_samples(crashed.eval)
        )
        if len(unresolved) > threshold:
            raise RecoveryThresholdExceeded(
                f"Refusing to resolve {len(unresolved)} in-progress samples "
                f"(incomplete_max={incomplete_max}). The log remains recoverable; "
                f"recover with incomplete_action='retry' or raise the threshold."
            )

    # Resolve metrics before anything is written, so a failure leaves the
    # crashed log and buffer intact for a rerun with trust_log=True
    log_metrics = _resolve_recovery_metrics(crashed, trust_log, untrusted_metrics)

    # Step 3: Determine recovery path and write
    buffer = recovery_data.buffer
    streaming_buffer: SampleBufferFilestore | None = None
    streaming_summaries: list[tuple[EvalSampleSummary, bool]] | None = None

    if isinstance(buffer, SampleBufferFilestore):
        # Streaming path: pass buffer handle to writer for segment-at-a-time
        streaming_buffer = buffer
        streaming_summaries = [
            (summary, False) for summary in recovery_data.completed
        ] + [(summary, True) for summary in recovery_data.in_progress]

    # Lazy generator for non-filestore (database) buffers
    def _buffer_samples() -> Iterator[tuple[EvalSample, bool]]:
        if buffer is None or isinstance(buffer, SampleBufferFilestore):
            return

        all_summaries = [(summary, False) for summary in recovery_data.completed] + [
            (summary, True) for summary in recovery_data.in_progress
        ]

        for summary, is_in_progress in all_summaries:
            entry = _sample_filename(summary.id, summary.epoch)
            if entry in flushed_keys:
                continue

            sample_data = buffer.get_sample_data(summary.id, summary.epoch)

            if sample_data is not None:
                yield (
                    reconstruct_eval_sample(
                        summary,
                        sample_data,
                        sample_metadata=buffer.get_sample_metadata(
                            summary.id, summary.epoch
                        ),
                        sample_store=buffer.get_sample_store(summary.id, summary.epoch),
                        cancelled=is_in_progress,
                        incomplete_action=incomplete_action,
                        include_events=not no_events,
                    ),
                    is_in_progress,
                )

    # Step 4: Stream all samples into the recovered file.
    recovered_log = await write_recovered_eval_log(
        crashed,
        _buffer_samples(),
        write_output,
        streaming_buffer=streaming_buffer,
        streaming_summaries=streaming_summaries,
        flushed_keys=flushed_keys,
        no_events=no_events,
        incomplete_action=incomplete_action,
        stats=_stats,
        metrics=log_metrics,
        status=status,
        error_message=error_message,
        completed_at=completed_at,
        log_update=log_update,
        has_buffer=buffer is not None,
    )

    # For overwrite mode, move the temp file over the original and
    # re-read so lazy sample data points to the correct location.
    if final_output is not None:
        fs = filesystem(final_output)
        if is_s3_filename(final_output):
            # exact keys (rm/mv glob-expand `?`); boto3's managed copy goes
            # multipart past 5 GB and names an access point source correctly
            src_bucket, src_key = s3_bucket_and_key(write_output)
            dst_bucket, dst_key = s3_bucket_and_key(final_output)
            async with AsyncFilesystem() as afs:
                await anyio.to_thread.run_sync(
                    partial(
                        afs.s3_client().copy,
                        {"Bucket": src_bucket, "Key": src_key},
                        dst_bucket,
                        dst_key,
                    )
                )
                await afs.delete_file(write_output)
        else:
            fs.rm(final_output)
            fs.mv(write_output, final_output)
        recovered_log = await read_eval_log_async(final_output)

    # Cleanup buffer DB (only after successful write)
    remove_buffer = cleanup is True or (
        cleanup == "finalized" and recovered_log.status == "success"
    )
    if remove_buffer and recovery_data.buffer is not None:
        recovery_data.buffer.cleanup()

    return recovered_log


def _resolve_recovery_metrics(
    crashed: CrashedEvalLog,
    trust_log: bool,
    untrusted_metrics: Literal["raise", "warn"],
) -> LogMetrics | None:
    """Rebuild the crashed log's metrics, or `None` to recover without results.

    With `untrusted_metrics="warn"` a failure is only warned about and the log
    is recovered anyway, so its message carries no advice for a manual rerun.
    Resolution stops at the first failure: if a registered metric or reducer
    fails to build before a missing name or a forbidden option is reached, the
    log is recovered without results with a warning rather than refused.
    """
    refuse = not trust_log and untrusted_metrics == "raise"
    header = EvalLog(
        version=crashed.version,
        eval=crashed.eval,
        plan=crashed.plan,
        status="error",
    )
    try:
        return resolve_log_metrics(
            header,
            trust_log=trust_log,
            reducer_advice=RECOVER_REDUCER_ADVICE if refuse else None,
            trust_log_advice=refuse,
        )
    except (RegistryNameNotFound, DisallowedRegistryArg) as ex:
        if refuse:
            raise
        logger.warning(f"Unable to recompute metrics for recovered log: {ex}")
    except Exception as ex:
        logger.warning(f"Unable to recompute metrics for recovered log: {ex}")
    return None


def _superseded_by_buffer(
    crashed: CrashedEvalLog, recovery_data: BufferRecoveryData
) -> set[str]:
    """Sample entries in the crashed log that the buffer holds a newer entry for.

    A seeded retry attempt's log carries the prior attempt's records for the
    very keys it re-runs. Where this attempt re-ran such a key — completing
    it, or still running it at the crash — without reaching a destination
    flush, the buffer's entry is the newer result and must not be shadowed by
    the inherited record. The same holds for a sample requeued after its
    completion was flushed. "Newer" is decided from the timestamps both
    sides already carry: the buffer entry started after the log's record
    ended (``sample_record_time``). A record this attempt flushed always
    predates its own start, so it stays authoritative; a record missing
    either timestamp stays authoritative too (today's behavior; only logs
    and buffers written before realtime rows carried a start lack them).

    The comparison spans attempts, so it assumes their clocks agree to within
    the gap between the prior attempt finishing and the retry starting;
    ``TaskLogger.seed_from_prior`` warns at startup when the clock is seen
    to run behind the prior's records. Under undetected skew the inherited
    record wins, which is the pre-existing behavior for that key.
    """
    ended_at: dict[str, datetime] = {}
    for summary in crashed.summaries:
        ended = sample_record_time(summary)
        if ended is not None:
            ended_at[_sample_filename(summary.id, summary.epoch)] = ended
    superseded: set[str] = set()
    for summary in recovery_data.completed + recovery_data.in_progress:
        entry = _sample_filename(summary.id, summary.epoch)
        ended = ended_at.get(entry)
        started = _timestamp(summary.started_at)
        if ended is not None and started is not None and started > ended:
            superseded.add(entry)
    return superseded


def sample_record_time(summary: EvalSampleSummary) -> datetime | None:
    """The latest moment a logged sample record vouches for.

    Its completion, normally. A record with none is a recovered interruption:
    a still-running sample that recovery wrote from its realtime row, which
    knows only when the sample started (``completed_at`` stays unset, as the
    sample never completed). Its start is then the latest time it carries,
    and anything started after that is newer. Both fields are validated
    ``UtcDatetimeStr``, so they parse; ``None`` only for a record with neither.
    """
    return _timestamp(summary.completed_at) or _timestamp(summary.started_at)


def _timestamp(value: str | None) -> datetime | None:
    return datetime_from_iso_format_safe(value) if value is not None else None


def recoverable_eval_logs(
    log_dir: str | None = None,
    _db_dir: str | Path | None = None,
) -> list[RecoverableEvalLog]:
    """List eval logs that can be recovered.

    A log is recoverable when it has status "started" (crashed before
    completion), a corresponding sample buffer database exists (with a
    dead owning process), and no recovered file already exists.

    Args:
        log_dir: Log directory (defaults to INSPECT_LOG_DIR or ./logs).

    Returns:
        List of recoverable logs with recovery stats.
    """
    return run_coroutine(_recoverable_eval_logs_async(log_dir, _db_dir=_db_dir))


async def _recoverable_eval_logs_async(
    log_dir: str | None = None,
    _db_dir: str | Path | None = None,
) -> list[RecoverableEvalLog]:
    log_dir = log_dir or os.environ.get("INSPECT_LOG_DIR", "./logs") or "./logs"

    crashed_logs = await list_eval_logs_async(
        log_dir=log_dir,
        filter=lambda log: log.status == "started",
    )

    result: list[RecoverableEvalLog] = []

    for log_info in crashed_logs:
        location = log_info.name

        recovered_path = default_output_path(location)
        fs = filesystem(recovered_path)
        if fs.exists(recovered_path):
            continue

        recovery_data = read_buffer_recovery_data(location, db_dir=_db_dir)
        if recovery_data is None:
            continue

        completed = len(recovery_data.completed)
        in_progress = len(recovery_data.in_progress)

        try:
            crashed = await read_crashed_eval_log(location)
            flushed = len(crashed.sample_entries)
            total = expected_samples(crashed.eval)
        except Exception:
            flushed = 0
            total = 0

        result.append(
            RecoverableEvalLog(
                log=log_info,
                flushed_samples=flushed,
                completed_samples=completed,
                in_progress_samples=in_progress,
                total_samples=total,
                source=recovery_data.source,
            )
        )

    return result
