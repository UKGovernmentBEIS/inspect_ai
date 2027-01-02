"""Write recovered .eval files."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from logging import getLogger
from typing import Any, Iterator, Literal, NamedTuple

from pydantic import ValidationError

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem, s3_bucket_and_key
from inspect_ai._util.constants import get_deserializing_context
from inspect_ai._util.error import EvalError
from inspect_ai._util.zip_common import ZipEntry
from inspect_ai.log._condense import condense_sample
from inspect_ai.log._edit import LogUpdate
from inspect_ai.log._log import (
    EvalLog,
    EvalResults,
    EvalSample,
    EvalSampleReductions,
    EvalSampleSummary,
    EvalSpec,
    EvalStats,
    EvalStatus,
)
from inspect_ai.log._metric import LogMetrics
from inspect_ai.log._recorders.buffer.filestore import SampleBufferFilestore
from inspect_ai.log._recorders.eval import (
    EvalRecorder,
    ZipLogFile,
    _journal_summary_file,
    _journal_summary_path,
    _sample_filename,
)
from inspect_ai.log._sentinel_stats import SentinelEvalStats, add_sample_sentinel_stats
from inspect_ai.log._shards._write import (
    SampleMember,
    _ScoringFields,
    copy_sample_member,
)
from inspect_ai.model._model_output import ModelUsage
from inspect_ai.scorer._metric import Score

from ._read import CrashedEvalLog, read_flushed_sample
from ._reconstruct import IncompleteAction
from ._stream import _write_sample_streaming

logger = getLogger(__name__)

# Flush to disk every N samples to bound memory
_FLUSH_INTERVAL = 10


@dataclass
class RecoveryStats:
    """Counts tracked during streaming recovery, without re-reading samples."""

    sample_count: int = 0
    failed_count: int = 0
    in_progress_count: int = 0
    not_finalized_reason: str | None = None
    """Why a resolving disposition left the log with status "error".

    Set only when `incomplete_action="error"` did not finalize the log, so
    callers can tell "expected samples are missing" (retryable by design)
    apart from "metrics could not be recomputed" (nothing left to run, but
    the log will still be retried).
    """


def expected_samples(eval: EvalSpec) -> int:
    """Total samples the eval expected to run (selected samples x epochs).

    `EvalDataset.sample_ids` is recorded after `limit` / `sample_id` slicing
    (it is what the task logger sizes its own sample total from), whereas
    `EvalDataset.samples` is the unsliced dataset size — so a limited eval
    must be sized from the ids or it can never be complete. Logs written
    before ids were recorded fall back to the dataset size.
    """
    if eval.dataset is None:
        return 0
    if eval.dataset.sample_ids is not None:
        dataset_samples = len(eval.dataset.sample_ids)
    else:
        dataset_samples = eval.dataset.samples or 0
    return dataset_samples * (eval.config.epochs or 1)


def expected_sample_keys(eval: EvalSpec) -> set[str] | None:
    """Sample entry keys (`_sample_filename`) the eval expected to write.

    One key per `(sample_id, epoch)` in `sample_ids x epochs`, or `None` for
    logs written before ids were recorded (callers fall back to counting).
    """
    if eval.dataset is None or eval.dataset.sample_ids is None:
        return None
    epochs = eval.config.epochs or 1
    return {
        _sample_filename(id, epoch)
        for id in eval.dataset.sample_ids
        for epoch in range(1, epochs + 1)
    }


async def write_recovered_eval_log(
    crashed: CrashedEvalLog,
    buffer_samples: Iterator[tuple[EvalSample, bool]],
    output: str,
    *,
    streaming_buffer: SampleBufferFilestore | None = None,
    streaming_summaries: list[tuple[EvalSampleSummary, bool]] | None = None,
    flushed_keys: set[str] | None = None,
    no_events: bool = False,
    incomplete_action: IncompleteAction = "retry",
    stats: RecoveryStats | None = None,
    metrics: LogMetrics | None,
    status: Literal["error", "cancelled"] = "error",
    error_message: str | None = None,
    completed_at: datetime | None = None,
    log_update: LogUpdate | None = None,
    has_buffer: bool = True,
) -> EvalLog:
    """Write a recovered .eval file with true streaming.

    Flushed samples are copied from the crashed .eval file as compressed
    bytes; one the copy cannot take is read whole and rewritten. Buffer DB
    samples are consumed from the provided iterator one at a time, condensed
    and flushed to disk incrementally.

    When ``streaming_buffer`` is provided (filestore recovery), segments
    are processed one at a time via ``_write_sample_streaming`` and the
    ``buffer_samples`` iterator is ignored.

    Args:
        crashed: Start data from the crashed .eval file.
        buffer_samples: Iterator of (reconstructed buffer DB sample,
            is_in_progress) tuples.
        output: Output file path.
        streaming_buffer: If set, use streaming segment-at-a-time path.
        streaming_summaries: (summary, is_in_progress) tuples for streaming.
        flushed_keys: Sample entry keys already flushed (for dedup).
        no_events: Exclude event transcript from recovered samples.
        incomplete_action: Disposition for samples in progress at crash.
            With `"error"` they are resolved (final, recorded as operator
            terminations), and when every expected sample is then final the
            recovered log is finalized with `status="success"`; with
            `"retry"` (default) they become cancelled errors and the log
            keeps `status="error"` so retries re-run them.
        stats: If provided, populated with sample and failed counts so
            callers can report progress without re-reading the just-written
            file (which would trigger lazy loading of all samples).
        metrics: Reducers and metrics resolved from the crashed log's header
            (`resolve_log_metrics()`), or `None` to write the log without
            results.
        status: Status of the log when it is not finalized as "success".
        error_message: Message of the `EvalError` of a log with status
            "error" (default: "Eval recovered from crash").
        completed_at: `stats.completed_at` of the log (default: now).
        log_update: Appended to the crashed log's `log_updates`.
        has_buffer: Whether a sample buffer was found for the log.

    Returns:
        The written EvalLog (header only, samples on disk).
    """
    from inspect_ai._eval.task.results import eval_results
    from inspect_ai._util.file import dirname, filesystem
    from inspect_ai.scorer._metric import SampleScore

    if filesystem(output).is_s3():
        s3_bucket_and_key(output)
    output_dir = dirname(output)
    recorder = EvalRecorder(output_dir)

    await recorder.log_init(crashed.eval, location=output, clean=True)
    await recorder.log_start(crashed.eval, crashed.plan)

    zip_log = recorder.data[recorder._log_file_key(crashed.eval)]

    sample_count = 0
    failed_count = 0
    in_progress_count = 0
    written_keys: set[str] = set()
    stats_acc = _StatsAccumulator(crashed)
    scores_acc: list[dict[str, SampleScore]] = []
    # summaries of copied samples that have no journal row yet
    unjournaled: list[EvalSampleSummary] = []

    def _journal_copied() -> None:
        if unjournaled:
            zip_log._summary_counter += 1
            zip_log._zip_writestr(
                _journal_summary_path(_journal_summary_file(zip_log._summary_counter)),
                unjournaled,
            )
            unjournaled.clear()

    async def _flush() -> None:
        # journal first, so the flushed log lists every copied sample it holds
        _journal_copied()
        await recorder.flush(crashed.eval)

    async def _write_sample(sample: EvalSample, in_progress: bool = False) -> None:
        nonlocal sample_count, failed_count, in_progress_count
        if in_progress:
            in_progress_count += 1
        written_keys.add(_sample_filename(sample.id, sample.epoch))
        stats_acc.add_sample(sample)
        if sample.scores:
            scores_acc.append(
                {
                    name: SampleScore(
                        score=score,
                        sample_id=sample.id,
                        sample_metadata=sample.metadata,
                    )
                    for name, score in sample.scores.items()
                }
            )
        if sample.error is not None:
            failed_count += 1
        sample = condense_sample(sample)
        await recorder.log_sample(crashed.eval, sample)
        sample_count += 1
        if sample_count % _FLUSH_INTERVAL == 0:
            await _flush()

    # Stream flushed samples from the crashed .eval file one at a time
    # (only the authoritative ones: a seeded record the buffer supersedes is
    # left out, its key written from the buffer below)
    if crashed.sample_entries:
        # a summary that is not a completed sample's (as Inspect journaled
        # them before 0.3.93, without usage) cannot stand for its member
        journaled = {
            _sample_filename(s.id, s.epoch): s for s in crashed.summaries if s.completed
        }
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, crashed.location, verify_crc=True)
            for entry_name in crashed.sample_entries:
                if flushed_keys is not None and entry_name not in flushed_keys:
                    continue
                journal_summary = journaled.get(entry_name)
                copied = (
                    await _copy_flushed_sample(
                        zip_log,
                        reader,
                        await reader.get_member_entry(entry_name),
                        crashed.location,
                    )
                    if journal_summary is not None
                    else None
                )
                if journal_summary is None or copied is None:
                    await _write_sample(await read_flushed_sample(reader, entry_name))
                    continue
                if copied.error is not None and journal_summary.error is None:
                    # a streaming recovery journals an interrupted sample
                    # without the error it gives the sample
                    journal_summary = journal_summary.model_copy(
                        update={"error": copied.error}
                    )
                written_keys.add(entry_name)
                stats_acc.add_summary(journal_summary)
                unjournaled.append(journal_summary)
                zip_log._summaries.append(journal_summary)
                if copied.scores:
                    scores_acc.append(
                        {
                            name: SampleScore(
                                score=score,
                                sample_id=copied.id,
                                sample_metadata=copied.metadata,
                            )
                            for name, score in copied.scores.items()
                        }
                    )
                if copied.error is not None:
                    failed_count += 1
                sample_count += 1
                if sample_count % _FLUSH_INTERVAL == 0:
                    await _flush()
        _journal_copied()

    # Stream buffer samples
    if streaming_buffer is not None and streaming_summaries is not None:
        # Streaming path: process segments one at a time with bounded memory
        manifest = streaming_buffer.read_manifest()
        if manifest is not None:
            effective_flushed = flushed_keys or set()
            total_streaming = len(streaming_summaries)
            processed = 0
            for summary, is_in_progress in streaming_summaries:
                entry = _sample_filename(summary.id, summary.epoch)
                if entry in effective_flushed:
                    continue
                processed += 1
                if is_in_progress:
                    in_progress_count += 1
                seg_count = next(
                    (
                        len(sm.segments)
                        for sm in manifest.samples
                        if sm.summary.id == summary.id
                        and sm.summary.epoch == summary.epoch
                    ),
                    0,
                )
                logger.info(
                    f"Recovering sample {processed}/{total_streaming} "
                    f"id={summary.id} epoch={summary.epoch} segments={seg_count}"
                )
                written = _write_sample_streaming(
                    zip_log,
                    streaming_buffer,
                    summary,
                    manifest,
                    eval_spec=crashed.eval,
                    is_in_progress=is_in_progress,
                    incomplete_action=incomplete_action,
                    include_events=not no_events,
                )
                written_keys.add(entry)
                stats_acc.add_summary(written.summary)
                if is_in_progress or written.summary.error is not None:
                    failed_count += 1
                zip_log._summaries.append(written.summary)
                if written.scores:
                    scores_acc.append(
                        {
                            name: SampleScore(
                                score=score,
                                sample_id=written.summary.id,
                                sample_metadata=written.metadata,
                            )
                            for name, score in written.scores.items()
                        }
                    )
                sample_count += 1
                logger.info(
                    f"Recovered sample {processed}/{total_streaming} "
                    f"id={summary.id} epoch={summary.epoch}"
                )
                if sample_count % _FLUSH_INTERVAL == 0:
                    await _flush()
    else:
        # Non-streaming path: consume buffer_samples iterator
        for sample, in_progress in buffer_samples:
            await _write_sample(sample, in_progress)

    # Compute results from collected scores
    results: EvalResults | None = None
    reductions: list[EvalSampleReductions] | None = None

    header = EvalLog(
        version=crashed.version,
        eval=crashed.eval,
        plan=crashed.plan,
        status="error",
    )

    if metrics is not None:
        try:
            results, reductions = eval_results(
                samples=sample_count,
                scores=scores_acc,
                reducers=metrics.reducers,
                scorers=metrics.scorers,
                metrics=metrics.metrics,
                # failed_count covers errored and still-in-progress samples, so
                # the remainder is exactly the samples that completed cleanly
                completed_samples=sample_count - failed_count,
                headline_metric=header.eval.headline_metric,
                scorer_names=metrics.score_names,
            )
        except Exception as ex:
            logger.warning(f"Unable to recompute metrics for recovered log: {ex}")

    # A resolving disposition finalizes the log with status "success" when
    # every expected sample is final (present in the recovered log: flushed,
    # buffer-complete, or resolved) — nothing is left to run, so eval_set's
    # completeness predicate is satisfied and nothing will retry it. If
    # expected samples are missing entirely (never started, or lost between
    # flush and crash), the log keeps status "error" and stays retryable.
    # The check is by identity, not count: the written (id, epoch) keys must
    # be exactly the recorded `sample_ids x epochs`. A dynamic `sample_source`
    # records only its seed ids while produced samples are written under
    # their own, so a count could be satisfied with produced samples still
    # unstarted; a written id outside the recorded set keeps the log
    # retryable instead. Logs without recorded ids fall back to counting.
    # `fail_on_error` is deliberately not applied: the operator explicitly
    # chose to complete the eval; recording the resolved samples as errors
    # is for analysis honesty, not for status computation. Finalization also
    # requires recomputed results — without them the log would fail the
    # completeness predicate and be re-run despite its "success" status.
    expected_keys = expected_sample_keys(crashed.eval)
    if expected_keys is not None:
        complete = len(expected_keys) > 0 and written_keys == expected_keys
        missing = len(expected_keys - written_keys)
    else:
        expected = expected_samples(crashed.eval)
        complete = expected > 0 and sample_count >= expected
        missing = max(expected - sample_count, 0)
    finalized = incomplete_action == "error" and results is not None and complete

    # Under a resolving disposition, say why the log was not finalized: the
    # in-progress samples have already been rewritten as resolved either way,
    # and a retry of the recovered log re-runs them, which is expected when
    # samples are missing but surprising when only metrics failed.
    not_finalized_reason: str | None = None
    if incomplete_action == "error" and not finalized:
        if not complete:
            if missing > 0:
                not_finalized_reason = (
                    f"{missing} expected samples missing from the recovered log"
                )
            elif expected_keys is not None and len(expected_keys) > 0:
                not_finalized_reason = (
                    "written samples do not match the recorded sample ids"
                )
            else:
                not_finalized_reason = "the log records no expected sample count"
        else:
            not_finalized_reason = "metrics could not be recomputed"
            logger.warning(
                "Recovered log not finalized: every expected sample is final "
                "but metrics could not be recomputed, so the log keeps status "
                f"'{status}' and a retry will re-run the samples resolved during "
                "recovery."
            )

    final_status: EvalStatus
    error: EvalError | None = None
    if finalized:
        final_status = "success"
    else:
        final_status = status
        if status == "error":
            # Only the default error describes the recovery, and its text names
            # the buffer, so it is left out when there was none.
            traceback = ""
            if error_message is None:
                error_message = "Eval recovered from crash"
                if has_buffer:
                    traceback = "Eval process crashed; log recovered from sample buffer database.\n"
            error = EvalError(
                message=error_message, traceback=traceback, traceback_ansi=traceback
            )

    if stats is not None:
        stats.sample_count = sample_count
        stats.failed_count = failed_count
        stats.in_progress_count = in_progress_count
        stats.not_finalized_reason = not_finalized_reason

    log_updates = crashed.log_updates + ([log_update] if log_update else [])
    return await recorder.log_finish(
        crashed.eval,
        final_status,
        stats_acc.stats(completed_at),
        results,
        reductions,
        error=error,
        invalidated=crashed.invalidated,
        log_updates=log_updates or None,
        config_updates=crashed.config_updates or None,
    )


class _CopiedSample(NamedTuple):
    """What the writer needs from a flushed sample it copied."""

    id: int | str
    scores: dict[str, Score] | None
    metadata: dict[str, Any]
    error: str | None
    """The sample's error, as its summary gives it."""


async def _copy_flushed_sample(
    zip_log: ZipLogFile, reader: AsyncZipReader, entry: ZipEntry, location: str
) -> _CopiedSample | None:
    """Copy a flushed sample member's compressed bytes into the recovered log.

    Returns None, with the copy removed from the directory, for a member the
    parse of its kept fields cannot vouch for (a deprecated field, kept fields
    that do not validate, or an id or epoch other than its name's); the
    caller then reads the sample whole.
    """
    # recovery is this recorder's only task, so the copy does not take its lock
    zf = zip_log._zip
    assert zf is not None
    member_count = len(zf.filelist)
    parsed = await copy_sample_member(
        zf, entry.filename, SampleMember(reader, entry, location)
    )
    fields: _ScoringFields | None = None
    if not parsed.deprecated:
        try:
            fields = _ScoringFields.model_validate(
                parsed.fields, context=get_deserializing_context()
            )
        except ValidationError:
            pass
    if fields is None or _sample_filename(fields.id, fields.epoch) != entry.filename:
        # as buffer_sample_streaming drops a failed member: its bytes stay, unlisted
        del zf.filelist[member_count:]
        zf.NameToInfo.pop(entry.filename, None)
        return None
    return _CopiedSample(
        id=fields.id,
        scores=fields.scores,
        metadata=fields.metadata,
        error=fields.error.message if fields.error is not None else None,
    )


def default_output_path(location: str) -> str:
    """Compute default output path for a recovered .eval file."""
    if location.endswith(".eval"):
        return location[:-5] + "-recovered.eval"
    return location + "-recovered"


class _StatsAccumulator:
    """Incrementally accumulates EvalStats from streamed samples."""

    def __init__(self, crashed: CrashedEvalLog) -> None:
        self._started_at: str | None = crashed.eval.created
        self._model_usage: dict[str, ModelUsage] = {}
        self._role_usage: dict[str, ModelUsage] = {}
        self._sentinel_stats: dict[str, SentinelEvalStats] = {}

    def add_sample(self, sample: EvalSample) -> None:
        self._add_stats(sample.started_at, sample.model_usage, sample.role_usage)
        add_sample_sentinel_stats(self._sentinel_stats, sample.sentinel_stats)

    def add_summary(self, summary: EvalSampleSummary) -> None:
        self._add_stats(summary.started_at, summary.model_usage, summary.role_usage)
        add_sample_sentinel_stats(self._sentinel_stats, summary.sentinel_stats)

    def _add_stats(
        self,
        started_at: str | None,
        model_usage: dict[str, ModelUsage],
        role_usage: dict[str, ModelUsage],
    ) -> None:
        if started_at and (not self._started_at or started_at < self._started_at):
            self._started_at = started_at

        for model, usage in model_usage.items():
            if model not in self._model_usage:
                self._model_usage[model] = ModelUsage()
            self._model_usage[model] += usage
        for role, usage in role_usage.items():
            if role not in self._role_usage:
                self._role_usage[role] = ModelUsage()
            self._role_usage[role] += usage

    def stats(self, completed_at: datetime | None = None) -> EvalStats:
        return EvalStats(
            started_at=self._started_at or "",
            completed_at=(completed_at or datetime.now(timezone.utc)).isoformat(),
            model_usage=self._model_usage,
            role_usage=self._role_usage,
            sentinel_stats=self._sentinel_stats or None,
        )
