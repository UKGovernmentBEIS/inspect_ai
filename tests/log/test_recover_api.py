"""End-to-end tests for the recovery API."""

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from zipfile import ZipFile

import anyio
import pytest
from pydantic_core import to_jsonable_python
from test_helpers.buffer import DEAD_PID, simulate_crashed_buffer_db
from test_helpers.utils import skip_if_trio

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.constants import LOG_SCHEMA_VERSION
from inspect_ai._util.error import EvalError
from inspect_ai.event._model import ModelEvent
from inspect_ai.log._edit import (
    LogUpdate,
    MetadataEdit,
    ProvenanceData,
    TagsEdit,
    edit_eval_log,
    invalidate_samples,
)
from inspect_ai.log._file import read_eval_log_async, write_eval_log_async
from inspect_ai.log._log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalPlan,
    EvalSample,
    EvalSampleSummary,
    EvalSpec,
)
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.eval import HEADER_JSON, LogStart
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.log._recover import (
    IncompleteAction,
    RecoveryNotAvailable,
    RecoveryStats,
    RecoveryThresholdExceeded,
    recover_eval_log_async,
    recoverable_eval_logs,
)
from inspect_ai.log._recover._api import _recoverable_eval_logs_async
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.scorer._metric import Score


def _make_eval_spec(
    task: str = "test_task",
    samples: int = 4,
    sample_ids: list[int] | None = None,
) -> EvalSpec:
    return EvalSpec(
        created=datetime.now(timezone.utc).isoformat(),
        task=task,
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=samples, sample_ids=sample_ids),
        config=EvalConfig(),
    )


def _make_sample(
    id: int,
    epoch: int = 1,
    *,
    errored: bool = False,
    interrupted: bool = False,
    age: timedelta | None = None,
    at: datetime | None = None,
) -> EvalSample:
    """A flushed sample record; ``age`` dates it into the past, ``at`` exactly.

    ``interrupted`` is a recovered interruption: an earlier recovery wrote the
    still-running sample from its realtime row, so it carries a start and an
    error but no completion.
    """
    now = datetime.now(timezone.utc)
    completed = at if at is not None else now - age if age is not None else now
    return EvalSample(
        id=id,
        epoch=epoch,
        input=f"input {id}",
        target=f"target {id}",
        output=ModelOutput.from_content(model="mockllm/model", content=f"output {id}"),
        messages=[],
        scores=None
        if errored or interrupted
        else {"accuracy": Score(value="C", answer="C")},
        error=EvalError(
            message="CancelledError()" if interrupted else f"prior failure {id}",
            traceback="",
            traceback_ansi="",
        )
        if errored or interrupted
        else None,
        started_at=(completed - timedelta(seconds=1)).isoformat(),
        completed_at=None if interrupted else completed.isoformat(),
    )


def _to_json(obj: object) -> str:
    return json.dumps(to_jsonable_python(obj, exclude_none=True))


def _make_model_event(content: str) -> ModelEvent:
    return ModelEvent(
        model="mockllm/model",
        input=[ChatMessageUser(content="test input")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput.from_content(model="mockllm/model", content=content),
    )


def _write_crashed_eval(
    path: str,
    samples: list[EvalSample] | None = None,
    task: str = "test_task",
    eval_spec: EvalSpec | None = None,
) -> LogStart:
    """Write a synthetic crashed .eval ZIP file (no header.json)."""
    eval_spec = eval_spec or _make_eval_spec(task)
    plan = EvalPlan()
    log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

    with ZipFile(path, "w") as zf:
        zf.writestr("_journal/start.json", _to_json(log_start))
        if samples:
            summaries = []
            for sample in samples:
                zf.writestr(
                    f"samples/{sample.id}_epoch_{sample.epoch}.json",
                    _to_json(sample),
                )
                summaries.append(sample.summary())
            zf.writestr("_journal/summaries/1.json", _to_json(summaries))

    return log_start


def _create_buffer_db(
    location: str,
    completed_ids: list[int],
    in_progress_ids: list[int],
    db_dir: str | None = None,
    *,
    in_progress_started: bool = True,
    started_at: datetime | None = None,
) -> SampleBufferDatabase:
    """Create a buffer DB with a dead PID (simulating crashed process).

    ``started_at`` dates every row's start exactly (default: now).
    ``in_progress_started=False`` opens the running samples' rows without a
    start, as evals before realtime rows carried one did.
    """
    db_path = Path(db_dir) if db_dir else None
    buffer = SampleBufferDatabase(location, create=True, db_dir=db_path)
    row_started_at = (started_at or datetime.now(timezone.utc)).isoformat()

    for id in completed_ids:
        started = EvalSampleSummary(
            id=id,
            epoch=1,
            input=f"input {id}",
            target=f"target {id}",
            started_at=row_started_at,
        )
        buffer.start_sample(started)
        buffer.log_events(
            [SampleEvent(id=id, epoch=1, event=_make_model_event(f"output {id}"))]
        )
        completed = EvalSampleSummary(
            id=id,
            epoch=1,
            input=f"input {id}",
            target=f"target {id}",
            scores={"accuracy": Score(value="C", answer="C")},
            started_at=row_started_at,
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        buffer.complete_sample(completed, sample_metadata=None)

    for id in in_progress_ids:
        started = EvalSampleSummary(
            id=id,
            epoch=1,
            input=f"input {id}",
            target=f"target {id}",
            started_at=row_started_at if in_progress_started else None,
        )
        buffer.start_sample(started)
        buffer.log_events(
            [SampleEvent(id=id, epoch=1, event=_make_model_event(f"partial {id}"))]
        )

    # simulate a crashed process: snapshot the DB (incl. hot WAL) under a dead PID
    simulate_crashed_buffer_db(buffer)

    return buffer


async def test_recover_eval_log_end_to_end() -> None:
    """Full recovery: crashed .eval + buffer DB with mixed samples."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.status == "error"
            assert log.error is not None
            assert log.samples is not None
            assert len(log.samples) == 4

            read_log = await read_eval_log_async(output_path)
            assert read_log.status == "error"
            assert read_log.samples is not None
            assert len(read_log.samples) == 4


async def test_recover_prefers_buffer_entries_over_seeded_prior_records() -> None:
    """A seeded retry's inherited records do not shadow the buffer's newer results.

    The crashed log is a retry attempt seeded from the prior log: sample 1
    (clean) and samples 2 and 3 (errored) are the prior attempt's records,
    completed minutes before this attempt began. In this attempt, 2 re-ran
    and succeeded and 3 was still running at the crash; neither reached a
    destination flush. Recovery must take both from the buffer (2 as its
    success, 3 as an in-progress reconstruction) — their entries started
    after the inherited records completed — and keep the inherited record
    only for 1, which the buffer knows nothing about.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            age = timedelta(minutes=5)
            seeded = [
                _make_sample(1, age=age),
                _make_sample(2, errored=True, age=age),
                _make_sample(3, errored=True, age=age),
            ]
            _write_crashed_eval(eval_path, samples=seeded)
            _create_buffer_db(
                eval_path, completed_ids=[2], in_progress_ids=[3], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.status == "error"
            assert log.samples is not None
            by_id = {sample.id: sample for sample in log.samples}
            assert set(by_id) == {1, 2, 3}
            # the inherited clean record, untouched
            assert by_id[1].error is None and by_id[1].output.completion == "output 1"
            # the buffer's success supersedes the inherited failure
            assert by_id[2].error is None
            assert (
                by_id[2].scores is not None and by_id[2].scores["accuracy"].value == "C"
            )
            assert any(getattr(e, "event", "") == "model" for e in by_id[2].events)
            # the in-progress re-run supersedes the inherited failure too: its partial
            # transcript is kept and the sample reads as interrupted, not as the old error
            assert by_id[3].error is not None
            assert "prior failure" not in by_id[3].error.message
            assert any(getattr(e, "event", "") == "model" for e in by_id[3].events)
            # the superseded records are left out, not written and then shadowed
            with ZipFile(output_path) as zf:
                members = [n for n in zf.namelist() if n.startswith("samples/")]
            assert len(members) == 3


async def test_recover_keeps_seeded_records_the_buffer_does_not_supersede() -> None:
    """Without a buffer entry, a still-seeded record is recovered as it is."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            age = timedelta(minutes=5)
            seeded = [_make_sample(1, age=age), _make_sample(2, errored=True, age=age)]
            _write_crashed_eval(eval_path, samples=seeded)
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.samples is not None
            by_id = {sample.id: sample for sample in log.samples}
            assert set(by_id) == {1, 2, 3}
            assert (
                by_id[2].error is not None
                and "prior failure 2" in by_id[2].error.message
            )
            assert by_id[3].error is None


async def test_recover_prefers_buffer_over_a_seeded_recovered_interruption() -> None:
    """An inherited recovered interruption yields to this attempt's newer result.

    The prior attempt crashed and was recovered with sample 2 still running,
    so its record is the interruption: a start, an error, no completion. The
    retry seeded that record, re-ran 2 to success, and crashed before the
    flush. The record's start is the latest time it carries, and the
    buffer's entry started after it, so the buffer wins.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            age = timedelta(minutes=5)
            seeded = [
                _make_sample(1, age=age),
                _make_sample(2, interrupted=True, age=age),
            ]
            _write_crashed_eval(eval_path, samples=seeded)
            _create_buffer_db(
                eval_path, completed_ids=[2], in_progress_ids=[], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )
            assert log.samples is not None
            by_id = {s.id: s for s in log.samples}
            assert set(by_id) == {1, 2}
            assert by_id[2].error is None
            assert by_id[2].completed_at is not None
            assert by_id[2].events


async def test_recover_keeps_the_record_when_a_running_row_has_no_start() -> None:
    """A realtime row without a start cannot claim to be newer than a record.

    Rows opened before they carried a start (older evals) leave the log's
    record authoritative, as recovery always treated flushed keys.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            _write_crashed_eval(
                eval_path,
                samples=[_make_sample(2, errored=True, age=timedelta(minutes=5))],
            )
            _create_buffer_db(
                eval_path,
                completed_ids=[],
                in_progress_ids=[2],
                db_dir=db_dir,
                in_progress_started=False,
            )

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )
            assert log.samples is not None
            (sample,) = log.samples
            assert sample.id == 2
            assert sample.error is not None and "prior failure" in sample.error.message


async def test_recover_orders_a_rerun_within_the_same_second() -> None:
    """A re-run started in the same second its inherited record completed wins.

    Prior failure completed at .100; the retry admitted the re-run at .800 and
    completed it before the crash. Sub-second precision on both sides is what
    orders them.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            failed_at = datetime(2026, 9, 11, 12, 0, 0, 100_000, tzinfo=timezone.utc)
            _write_crashed_eval(
                eval_path, samples=[_make_sample(2, errored=True, at=failed_at)]
            )
            _create_buffer_db(
                eval_path,
                completed_ids=[2],
                in_progress_ids=[],
                db_dir=db_dir,
                started_at=failed_at + timedelta(milliseconds=700),
            )

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )
            assert log.samples is not None
            (sample,) = log.samples
            assert sample.id == 2 and sample.error is None
            assert sample.events


async def test_recover_keeps_a_flushed_record_newer_than_its_buffer_entry() -> None:
    """A record this attempt flushed is authoritative over the buffer's entry.

    The buffer's entry for sample 2 started before the log's record of it
    completed — this attempt ran 2 and flushed the result — so the flushed
    record wins, exactly as recovery has always behaved for flushed keys.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            _create_buffer_db(
                eval_path, completed_ids=[2], in_progress_ids=[], db_dir=db_dir
            )
            _write_crashed_eval(eval_path, samples=[_make_sample(2)])

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )
            assert log.samples is not None
            (sample,) = log.samples
            assert sample.id == 2 and sample.error is None
            # the flushed record (no events), not the buffer's reconstruction
            assert not sample.events


async def test_recover_incomplete_action_error_finalizes() -> None:
    """incomplete_action='error' resolves in-progress samples and finalizes.

    All 4 expected samples are present (2 flushed, 1 buffer-complete, 1
    in-progress resolved as an error), so the recovered log finalizes with
    status 'success' and results covering the expected sample count.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                incomplete_action="error",
            )

            assert log.status == "success"
            assert log.error is None
            assert log.results is not None
            assert log.results.total_samples == 4

            read_log = await read_eval_log_async(output_path)
            assert read_log.status == "success"
            assert read_log.samples is not None
            assert len(read_log.samples) == 4

            resolved = next(s for s in read_log.samples if s.id == 4)
            assert resolved.error is not None
            assert "terminated by operator during recovery" in resolved.error.message
            assert resolved.scores is None

            completed = next(s for s in read_log.samples if s.id == 3)
            assert completed.error is None
            assert completed.scores is not None


async def test_recover_incomplete_action_error_missing_samples_stays_error() -> None:
    """Missing (never started) samples prevent finalization.

    Only 3 of the 4 expected samples are present, so the log keeps status
    'error' and remains retryable — while the in-progress sample is still
    marked with the operator-termination error.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)
            _create_buffer_db(
                eval_path, completed_ids=[], in_progress_ids=[3], db_dir=db_dir
            )

            stats = RecoveryStats()
            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                incomplete_action="error",
                _stats=stats,
            )

            assert log.status == "error"
            assert log.error is not None
            assert stats.not_finalized_reason == (
                "1 expected samples missing from the recovered log"
            )

            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            assert len(read_log.samples) == 3
            resolved = next(s for s in read_log.samples if s.id == 3)
            assert resolved.error is not None
            assert "terminated by operator during recovery" in resolved.error.message


async def test_recover_incomplete_action_error_metrics_failure_stays_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A metrics recompute failure blocks finalization and says so.

    Every expected sample is final, but without recomputed results the log
    would fail eval_set's completeness predicate, so it keeps status
    'error'. Unlike the missing-samples case this leaves nothing to run, so
    the reason is reported distinctly (stats + warning) rather than looking
    like missing samples.
    """
    from inspect_ai._eval.task import results as task_results

    def failing_eval_results(*args: object, **kwargs: object) -> object:
        raise RuntimeError("metric 'custom_metric' not found")

    monkeypatch.setattr(task_results, "eval_results", failing_eval_results)

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            stats = RecoveryStats()
            with caplog.at_level(logging.WARNING, logger="inspect_ai"):
                log = await recover_eval_log_async(
                    eval_path,
                    output=output_path,
                    cleanup=False,
                    _db_dir=db_dir,
                    incomplete_action="error",
                    _stats=stats,
                )

            assert log.status == "error"
            assert log.results is None
            assert stats.sample_count == 4
            assert stats.not_finalized_reason == "metrics could not be recomputed"
            assert any(
                "not finalized" in r.message
                and "metrics could not be recomputed" in r.message
                for r in caplog.records
            )

            # the in-progress sample was still resolved, so a retry re-runs it
            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            resolved = next(s for s in read_log.samples if s.id == 4)
            assert resolved.error is not None
            assert "terminated by operator during recovery" in resolved.error.message


async def test_recover_finalized_has_no_not_finalized_reason() -> None:
    """A finalized recovery, and the default disposition, report no reason."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")

            _write_crashed_eval(eval_path, samples=[_make_sample(1), _make_sample(2)])
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            cases: list[tuple[IncompleteAction, str]] = [
                ("retry", "retry.eval"),
                ("error", "err.eval"),
            ]
            for action, output_name in cases:
                stats = RecoveryStats()
                log = await recover_eval_log_async(
                    eval_path,
                    output=os.path.join(temp_dir, output_name),
                    cleanup=False,
                    _db_dir=db_dir,
                    incomplete_action=action,
                    _stats=stats,
                )
                assert stats.not_finalized_reason is None
                assert log.status == ("success" if action == "error" else "error")


async def test_recover_incomplete_max() -> None:
    """incomplete_max refuses to resolve too many in-progress samples."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)
            _create_buffer_db(
                eval_path, completed_ids=[], in_progress_ids=[3, 4], db_dir=db_dir
            )

            # count form: 2 in-progress > 1
            with pytest.raises(RecoveryThresholdExceeded):
                await recover_eval_log_async(
                    eval_path,
                    output=output_path,
                    cleanup=False,
                    _db_dir=db_dir,
                    incomplete_action="error",
                    incomplete_max=1,
                )

            # proportion form: 2 of 4 expected = 0.5 > 0.25
            with pytest.raises(RecoveryThresholdExceeded):
                await recover_eval_log_async(
                    eval_path,
                    output=output_path,
                    cleanup=False,
                    _db_dir=db_dir,
                    incomplete_action="error",
                    incomplete_max=0.25,
                )

            # nothing was written by the refused recoveries
            assert not os.path.exists(output_path)

            # at the threshold the recovery proceeds and finalizes
            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                incomplete_action="error",
                incomplete_max=2,
            )
            assert log.status == "success"


async def test_recover_incomplete_max_rejects_negative() -> None:
    """A negative incomplete_max is a configuration error, not a silent refusal.

    Zero stays valid (resolve only when nothing was in progress); the check
    runs before recovery so nothing is read or written.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            _write_crashed_eval(eval_path, samples=[_make_sample(1), _make_sample(2)])
            _create_buffer_db(
                eval_path, completed_ids=[3, 4], in_progress_ids=[], db_dir=db_dir
            )

            for incomplete_action in ("error", "retry"):
                with pytest.raises(ValueError, match="incomplete_max must be >= 0"):
                    await recover_eval_log_async(
                        eval_path,
                        output=output_path,
                        cleanup=False,
                        _db_dir=db_dir,
                        incomplete_action=incomplete_action,
                        incomplete_max=-1,
                    )
            assert not os.path.exists(output_path)

            # zero is a valid threshold: nothing in progress, so it finalizes
            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                incomplete_action="error",
                incomplete_max=0,
            )
            assert log.status == "success"


async def test_recover_incomplete_max_inert_under_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """incomplete_max has no effect (but warns) with incomplete_action='retry'."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            _write_crashed_eval(eval_path, samples=[_make_sample(1), _make_sample(2)])
            _create_buffer_db(
                eval_path, completed_ids=[], in_progress_ids=[3, 4], db_dir=db_dir
            )

            # 2 in-progress > 1 would be refused under "error", but under the
            # default disposition the guard does not apply
            with caplog.at_level(logging.WARNING, logger="inspect_ai"):
                log = await recover_eval_log_async(
                    eval_path,
                    output=output_path,
                    cleanup=False,
                    _db_dir=db_dir,
                    incomplete_max=1,
                )
            assert log.status == "error"
            assert os.path.exists(output_path)
            warnings = [
                r.message for r in caplog.records if "incomplete_max=1" in r.message
            ]
            assert len(warnings) == 1
            assert "no effect" in warnings[0]


async def test_recover_incomplete_action_error_finalizes_limited_eval() -> None:
    """A limited eval is sized from its selected sample ids, not the dataset.

    The dataset has 100 samples but the eval ran with a limit of 4 (recorded
    as `sample_ids`), and all 4 are present after recovery — so the log
    finalizes even though far fewer than `dataset.samples` were run.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(
                eval_path,
                samples=flushed,
                eval_spec=_make_eval_spec(samples=100, sample_ids=[1, 2, 3, 4]),
            )
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                incomplete_action="error",
            )

            assert log.status == "success"
            assert log.error is None
            assert log.results is not None
            assert log.results.total_samples == 4


async def test_recover_incomplete_action_error_unexpected_sample_stays_error() -> None:
    """Finalization is by sample identity, not by count.

    The log records `sample_ids=[1, 2, 3]` but sample 4 was also written (a
    dynamic `sample_source` records only its seed ids while produced samples
    carry their own). Four samples are present — enough by count — yet a
    written id outside the recorded set means produced samples may still be
    unstarted, so the log keeps status 'error' and stays retryable.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(
                eval_path,
                samples=flushed,
                eval_spec=_make_eval_spec(samples=3, sample_ids=[1, 2, 3]),
            )
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                incomplete_action="error",
            )

            assert log.status == "error"
            assert log.error is not None

            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            assert len(read_log.samples) == 4
            resolved = next(s for s in read_log.samples if s.id == 4)
            assert resolved.error is not None
            assert "terminated by operator during recovery" in resolved.error.message


async def test_recover_incomplete_max_proportion_of_limited_eval() -> None:
    """The proportion form of incomplete_max is relative to the selected samples.

    2 of the 4 selected samples are in progress (50%). Against the unsliced
    dataset size of 100 that would be 2%, so a guard of 0.4 must still refuse.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(
                eval_path,
                samples=flushed,
                eval_spec=_make_eval_spec(samples=100, sample_ids=[1, 2, 3, 4]),
            )
            _create_buffer_db(
                eval_path, completed_ids=[], in_progress_ids=[3, 4], db_dir=db_dir
            )

            with pytest.raises(RecoveryThresholdExceeded):
                await recover_eval_log_async(
                    eval_path,
                    output=output_path,
                    cleanup=False,
                    _db_dir=db_dir,
                    incomplete_action="error",
                    incomplete_max=0.4,
                )
            assert not os.path.exists(output_path)


async def test_recover_eval_log_preserves_completed_sample_metadata() -> None:
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            _write_crashed_eval(eval_path)

            initial = {"world": {f"cell-{i}": {"active": True} for i in range(80)}}
            final = {
                "world": {
                    **initial["world"],
                    "solver-added": {"active": False},
                }
            }
            summary = EvalSampleSummary(
                id=1,
                epoch=1,
                input="input 1",
                target="target 1",
                metadata=initial,
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            assert summary.metadata["world"] == "Key removed from summary (> 1k)"

            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            buffer.start_sample(summary)
            buffer.log_events(
                [SampleEvent(id=1, epoch=1, event=_make_model_event("output 1"))]
            )
            buffer.complete_sample(summary, sample_metadata=final)
            simulate_crashed_buffer_db(buffer)

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].metadata == final


async def test_recover_eval_log_no_buffer_db() -> None:
    """Recovery with no buffer DB raises RecoveryNotAvailable."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)

            with pytest.raises(RecoveryNotAvailable):
                await recover_eval_log_async(
                    eval_path, output=output_path, _db_dir=db_dir
                )


@pytest.mark.parametrize("partial_output", [False, True])
async def test_recover_no_buffer_allowed_uses_flushed_samples(
    tmp_path: Path, partial_output: bool
) -> None:
    """allow_no_buffer recovers the flushed samples alone, over a partial output."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = (tmp_path / "test-recovered.eval").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1), _make_sample(2)])
    if partial_output:  # what an interrupted recovery leaves: a log with no header
        _write_crashed_eval(output_path, samples=[_make_sample(1)])

    await recover_eval_log_async(
        eval_path,
        output=output_path,
        _db_dir=tmp_path / "bufferdb",
        allow_no_buffer=True,
    )

    read_log = await read_eval_log_async(output_path)
    assert read_log.status == "error"
    assert read_log.error is not None and read_log.error.traceback == ""
    assert read_log.log_updates is None
    assert read_log.samples is not None
    assert sorted(s.id for s in read_log.samples) == [1, 2]


async def test_recover_no_buffer_allowed_keeps_an_earlier_recovery(
    tmp_path: Path,
) -> None:
    """Without a buffer, recovery does not replace the log an earlier recovery wrote."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = (tmp_path / "test-recovered.eval").as_posix()
    db_dir = (tmp_path / "bufferdb").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])
    _create_buffer_db(eval_path, completed_ids=[2], in_progress_ids=[], db_dir=db_dir)
    # the first recovery uses the buffer and then removes it
    await recover_eval_log_async(eval_path, _db_dir=db_dir, allow_no_buffer=True)

    with pytest.raises(RecoveryNotAvailable, match="not replacing"):
        await recover_eval_log_async(eval_path, _db_dir=db_dir, allow_no_buffer=True)

    read_log = await read_eval_log_async(output_path)
    assert read_log.samples is not None
    assert sorted(s.id for s in read_log.samples) == [1, 2]


async def test_recover_no_buffer_allowed_refuses_a_live_run(tmp_path: Path) -> None:
    """A buffer DB owned by a running process means the eval has not ended."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = tmp_path / "test-recovered.eval"
    db_dir = tmp_path / "bufferdb"
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])
    live = SampleBufferDatabase(eval_path, create=True, db_dir=db_dir)
    try:
        with pytest.raises(RecoveryNotAvailable, match="still running"):
            await recover_eval_log_async(
                eval_path,
                output=output_path.as_posix(),
                _db_dir=db_dir,
                allow_no_buffer=True,
            )
    finally:
        live.cleanup()
    assert not output_path.exists()


@pytest.mark.parametrize(
    "header,reason",
    [('{"status": "success"}', "status 'success'"), ("[]", "not a JSON object")],
)
async def test_recover_refuses_header_that_is_not_started(
    tmp_path: Path, header: str, reason: str
) -> None:
    """A finished log or an unusable header.json is refused, naming the log and why."""
    eval_path = (tmp_path / "test.eval").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])
    with ZipFile(eval_path, "a") as zf:
        zf.writestr(HEADER_JSON, header)

    with pytest.raises(RecoveryNotAvailable, match=reason) as excinfo:
        await recover_eval_log_async(
            eval_path, _db_dir=tmp_path / "bufferdb", allow_no_buffer=True
        )

    assert eval_path in str(excinfo.value)


async def test_recover_rejects_error_message_with_cancelled(tmp_path: Path) -> None:
    """A cancelled log has no error, so a message for one is refused up front."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = tmp_path / "test-recovered.eval"
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])

    with pytest.raises(ValueError, match="error_message"):
        await recover_eval_log_async(
            eval_path,
            output=output_path.as_posix(),
            _db_dir=tmp_path / "bufferdb",
            allow_no_buffer=True,
            status="cancelled",
            error_message="Run killed",
        )

    assert not output_path.exists()


@pytest.mark.parametrize(
    "status,error_message,expected_message",
    [
        ("error", None, "Eval recovered from crash"),
        ("error", "Run killed", "Run killed"),
        ("cancelled", None, None),
    ],
)
async def test_recover_status_and_error_message(
    tmp_path: Path,
    status: Literal["error", "cancelled"],
    error_message: str | None,
    expected_message: str | None,
) -> None:
    """The recovered log takes the caller's status; cancelled has no default error."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = (tmp_path / "test-recovered.eval").as_posix()
    db_dir = (tmp_path / "bufferdb").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])
    _create_buffer_db(eval_path, completed_ids=[2], in_progress_ids=[3], db_dir=db_dir)

    await recover_eval_log_async(
        eval_path,
        output=output_path,
        _db_dir=db_dir,
        status=status,
        error_message=error_message,
    )

    read_log = await read_eval_log_async(output_path, header_only=True)
    assert read_log.status == status
    if expected_message is None:
        assert read_log.error is None
    else:
        assert read_log.error is not None
        assert read_log.error.message == expected_message
        # only the default error describes the recovery
        assert bool(read_log.error.traceback) == (error_message is None)


async def test_recover_finalized_ignores_error_message(tmp_path: Path) -> None:
    """A log finalized by incomplete_action="error" is "success", without error."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = (tmp_path / "test-recovered.eval").as_posix()
    db_dir = (tmp_path / "bufferdb").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1), _make_sample(2)])
    _create_buffer_db(eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir)

    await recover_eval_log_async(
        eval_path,
        output=output_path,
        _db_dir=db_dir,
        incomplete_action="error",
        error_message="Run killed",
    )

    read_log = await read_eval_log_async(output_path, header_only=True)
    assert read_log.status == "success"
    assert read_log.error is None


async def test_recover_completed_at(tmp_path: Path) -> None:
    """completed_at sets the recovered log's stats.completed_at."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = (tmp_path / "test-recovered.eval").as_posix()
    db_dir = (tmp_path / "bufferdb").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])
    _create_buffer_db(eval_path, completed_ids=[2], in_progress_ids=[], db_dir=db_dir)
    completed_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    await recover_eval_log_async(
        eval_path, output=output_path, _db_dir=db_dir, completed_at=completed_at
    )

    read_log = await read_eval_log_async(output_path, header_only=True)
    assert read_log.stats.completed_at == completed_at.isoformat()


@pytest.mark.parametrize("header_only", [True, False])
async def test_recover_appends_log_update_to_started_header(
    tmp_path: Path, header_only: bool
) -> None:
    """An edited crashed log keeps its edits and invalidation, plus the caller's update."""
    eval_path = (tmp_path / "test.eval").as_posix()
    output_path = (tmp_path / "test-recovered.eval").as_posix()
    db_dir = (tmp_path / "bufferdb").as_posix()
    _write_crashed_eval(eval_path, samples=[_make_sample(1)])
    editor = ProvenanceData(author="editor")
    edited = await read_eval_log_async(eval_path, header_only=header_only)
    edited = edit_eval_log(edited, [TagsEdit(tags_add=["reviewed"])], editor)
    if not header_only:  # invalidating a sample rewrites the whole log
        edited = invalidate_samples(edited, "all", editor)
    await write_eval_log_async(edited, eval_path, header_only=header_only)
    assert edited.log_updates is not None
    _create_buffer_db(eval_path, completed_ids=[2], in_progress_ids=[], db_dir=db_dir)
    recovered = LogUpdate(
        edits=[MetadataEdit(metadata_set={"recovered_by": "platform"})],
        provenance=ProvenanceData(author="platform", reason="run was killed"),
    )

    await recover_eval_log_async(
        eval_path, output=output_path, _db_dir=db_dir, log_update=recovered
    )

    read_log = await read_eval_log_async(output_path)
    assert read_log.log_updates == [*edited.log_updates, recovered]
    assert read_log.invalidated == (not header_only)
    assert read_log.tags == ["reviewed"]
    assert read_log.metadata == {"recovered_by": "platform"}
    assert read_log.samples is not None
    assert sorted(s.id for s in read_log.samples) == [1, 2]


async def test_recover_eval_log_cleanup() -> None:
    """Verify buffer DB is cleaned up after recovery and content is preserved."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            _write_crashed_eval(eval_path)
            buffer = _create_buffer_db(
                eval_path, completed_ids=[1], in_progress_ids=[], db_dir=db_dir
            )
            db_path = buffer.db_path

            assert db_path.exists()

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=True, _db_dir=db_dir
            )

            assert not db_path.exists()
            assert log.samples is not None
            assert len(log.samples) >= 1


async def test_recover_eval_log_no_cleanup() -> None:
    """Verify buffer DB is preserved when cleanup=False."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            _write_crashed_eval(eval_path)
            _create_buffer_db(
                eval_path, completed_ids=[1], in_progress_ids=[], db_dir=db_dir
            )

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            # Buffer DB dir should still have files
            assert any(Path(db_dir).rglob("*.db"))


async def test_recover_eval_log_default_output_path() -> None:
    """Verify default output path is <name>-recovered.eval."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "mylog.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")

            _write_crashed_eval(eval_path)
            _create_buffer_db(
                eval_path, completed_ids=[1], in_progress_ids=[], db_dir=db_dir
            )

            await recover_eval_log_async(eval_path, _db_dir=db_dir)

            expected = os.path.join(temp_dir, "mylog-recovered.eval")
            assert os.path.exists(expected)


def test_recoverable_eval_logs() -> None:
    """Test discovery of recoverable logs."""
    with tempfile.TemporaryDirectory() as temp_dir:
        db_dir = os.path.join(temp_dir, "bufferdb")

        crashed_path = os.path.join(temp_dir, "crashed.eval")
        _write_crashed_eval(crashed_path)
        _create_buffer_db(
            crashed_path, completed_ids=[1], in_progress_ids=[2], db_dir=db_dir
        )

        # Create a complete log (should be excluded)
        complete_path = os.path.join(temp_dir, "complete.eval")
        eval_spec = _make_eval_spec("complete_task")
        plan = EvalPlan()
        log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)
        with ZipFile(complete_path, "w") as zf:
            zf.writestr("_journal/start.json", _to_json(log_start))
            header = EvalLog(
                version=LOG_SCHEMA_VERSION,
                eval=eval_spec,
                plan=plan,
                status="success",
            )
            zf.writestr(HEADER_JSON, _to_json(header))

        result = recoverable_eval_logs(log_dir=temp_dir, _db_dir=db_dir)

        assert len(result) == 1
        assert "crashed.eval" in result[0].log.name
        assert result[0].completed_samples == 1
        assert result[0].in_progress_samples == 1


def test_recoverable_eval_logs_excludes_already_recovered() -> None:
    """Test that already-recovered logs are excluded."""
    with tempfile.TemporaryDirectory() as temp_dir:
        db_dir = os.path.join(temp_dir, "bufferdb")

        crashed_path = os.path.join(temp_dir, "test.eval")
        _write_crashed_eval(crashed_path)
        _create_buffer_db(
            crashed_path, completed_ids=[1], in_progress_ids=[], db_dir=db_dir
        )

        # Create the recovered file (simulating prior recovery)
        recovered_path = os.path.join(temp_dir, "test-recovered.eval")
        eval_spec = _make_eval_spec()
        plan = EvalPlan()
        log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)
        with ZipFile(recovered_path, "w") as zf:
            zf.writestr("_journal/start.json", _to_json(log_start))
            header = EvalLog(
                version=LOG_SCHEMA_VERSION,
                eval=eval_spec,
                plan=plan,
                status="error",
            )
            zf.writestr(HEADER_JSON, _to_json(header))

        result = recoverable_eval_logs(log_dir=temp_dir, _db_dir=db_dir)
        assert len(result) == 0


def test_recover_async_paths_trio() -> None:
    """Regression: async recovery + discovery must work under a trio backend.

    ``recover_eval_log_async()`` and ``_recoverable_eval_logs_async()`` list
    logs through ``list_eval_logs_async`` / the async header read. A regression
    would let them fall through to the sync ``read_eval_log()``, which raises
    ``RuntimeError`` inside a trio async context. Runs via
    ``anyio.run(backend="trio")`` so the trio path is exercised on regular CI,
    which has no ``--runtrio`` leg (see the NOTE above the trio tests in
    test_eval_log.py). Deliberately runs without a caller-provided
    ``AsyncFilesystem`` — the public API must be self-contained, entering one
    itself wherever it needs async file access.
    """

    async def check() -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            flushed = [_make_sample(1), _make_sample(2)]
            _write_crashed_eval(eval_path, samples=flushed)
            _create_buffer_db(
                eval_path, completed_ids=[3], in_progress_ids=[4], db_dir=db_dir
            )

            # Async discovery helper must resolve the crashed log under trio.
            recoverable = await _recoverable_eval_logs_async(
                log_dir=temp_dir, _db_dir=db_dir
            )
            assert len(recoverable) == 1
            assert "test.eval" in recoverable[0].log.name

            # Async recovery must combine flushed + buffered samples under trio.
            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )
            assert log.samples is not None
            assert len(log.samples) == 4

    anyio.run(check, backend="trio")


def test_sync_recoverable_eval_logs_raises_under_trio() -> None:
    """Sync discovery is still trio-prohibited (the run_coroutine guard)."""
    import warnings

    async def check() -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with warnings.catch_warnings():
                # run_coroutine raises before awaiting the coroutine it was given.
                warnings.simplefilter("ignore", RuntimeWarning)
                with pytest.raises(RuntimeError, match="run_coroutine"):
                    recoverable_eval_logs(log_dir=temp_dir)

    anyio.run(check, backend="trio")


@skip_if_trio
@pytest.mark.parametrize("own_buffer", [False, True])
async def test_recover_takes_only_its_own_buffer_db_for_a_question_mark_name(
    mock_s3: None, tmp_path: Path, own_buffer: bool
) -> None:
    """The log's file name is not a pattern: `run?1` must not take `runA1`'s buffer."""
    import boto3

    local = (tmp_path / "run.eval").as_posix()
    _write_crashed_eval(local, samples=[_make_sample(1)])
    boto3.client("s3").upload_file(local, "test-bucket", "buffers/run?1.eval")
    log = "s3://test-bucket/buffers/run?1.eval"
    db_dir = (tmp_path / "bufferdb").as_posix()
    if own_buffer:
        own = _create_buffer_db(log, [2], [], db_dir=db_dir)
        older = own.db_path.with_name(f"run?1.eval.{DEAD_PID}.db")
        os.utime(older, (0, 0))
    neighbor = _create_buffer_db(
        "s3://test-bucket/buffers/runA1.eval", [99], [], db_dir=db_dir
    )
    neighbor_db = neighbor.db_path.with_name(f"runA1.eval.{DEAD_PID}.db")

    async with AsyncFilesystem():
        recovered = await recover_eval_log_async(
            log,
            output=(tmp_path / "out.eval").as_posix(),
            _db_dir=db_dir,
            allow_no_buffer=True,
        )

    assert recovered.samples is not None
    assert sorted(s.id for s in recovered.samples) == ([1, 2] if own_buffer else [1])
    assert neighbor_db.exists()


# s3a:// reads the literal key through s3fs alone, so recovery to a local file
# works there as on main
@skip_if_trio
async def test_recover_s3a_log_at_a_leading_slash_key_with_a_hash(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3
    import shortuuid

    local = (tmp_path / "run.eval").as_posix()
    _write_crashed_eval(local, samples=[_make_sample(1)])
    root = f"s3a-{shortuuid.uuid()}"
    boto3.client("s3").upload_file(local, "test-bucket", f"/{root}/run#1.eval")
    log = f"s3a://test-bucket//{root}/run#1.eval"
    db_dir = (tmp_path / "bufferdb").as_posix()
    _create_buffer_db(log, [2], [], db_dir=db_dir)
    output = (tmp_path / "recovered.eval").as_posix()

    async with AsyncFilesystem():
        await recover_eval_log_async(log, output=output, _db_dir=db_dir)
        recovered = await read_eval_log_async(output)

    assert recovered.samples is not None
    assert sorted(s.id for s in recovered.samples) == [1, 2]


@skip_if_trio
async def test_recover_overwrite_at_a_leading_slash_s3_key_keeps_the_recovered_log(
    mock_s3: None, tmp_path: Path
) -> None:
    """The overwrite copies the key recovery wrote, not a literal '/' object."""
    import boto3
    import shortuuid

    local = (tmp_path / "run.eval").as_posix()
    _write_crashed_eval(local, samples=[_make_sample(1)])
    root = f"overwrite-{shortuuid.uuid()}"
    s3 = boto3.client("s3")
    s3.upload_file(local, "test-bucket", f"{root}/run.eval")
    s3.put_object(Bucket="test-bucket", Key=f"/{root}/run-recovered.eval", Body=b"x")
    log = f"s3://test-bucket//{root}/run.eval"
    db_dir = (tmp_path / "bufferdb").as_posix()
    _create_buffer_db(log, [2], [], db_dir=db_dir)

    async with AsyncFilesystem():
        await recover_eval_log_async(log, overwrite=True, _db_dir=db_dir)
        recovered = await read_eval_log_async(log)

    assert recovered.samples is not None
    assert sorted(s.id for s in recovered.samples) == [1, 2]
    unrelated = s3.get_object(Bucket="test-bucket", Key=f"/{root}/run-recovered.eval")
    assert unrelated["Body"].read() == b"x"


@skip_if_trio
async def test_recover_no_buffer_at_a_leading_slash_s3_key_keeps_an_earlier_recovery(
    mock_s3: None, tmp_path: Path
) -> None:
    """Without a buffer, an overwrite at a '//' URL keeps the earlier recovery."""
    import boto3
    import shortuuid

    local = (tmp_path / "run.eval").as_posix()
    _write_crashed_eval(local, samples=[_make_sample(1)])
    root = f"no-buffer-{shortuuid.uuid()}"
    s3 = boto3.client("s3")
    s3.upload_file(local, "test-bucket", f"{root}/run.eval")
    log = f"s3://test-bucket//{root}/run.eval"
    db_dir = (tmp_path / "bufferdb").as_posix()
    _create_buffer_db(log, [2], [], db_dir=db_dir)

    def objects() -> dict[str, bytes]:
        return {
            key: s3.get_object(Bucket="test-bucket", Key=key)["Body"].read()
            for key in (f"{root}/run.eval", f"{root}/run-recovered.eval")
        }

    async with AsyncFilesystem():
        # the first recovery uses the buffer and then removes it
        await recover_eval_log_async(
            log, output=log.replace("run.eval", "run-recovered.eval"), _db_dir=db_dir
        )
        before = objects()
        with pytest.raises(RecoveryNotAvailable, match="not replacing"):
            await recover_eval_log_async(
                log, overwrite=True, allow_no_buffer=True, _db_dir=db_dir
            )

    assert objects() == before
