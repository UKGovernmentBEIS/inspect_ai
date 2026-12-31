"""End-to-end recovery tests using realistic EvalRecorder-created .eval files."""

import os
import tempfile
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, NamedTuple

import pytest
from test_helpers.buffer import simulate_crashed_buffer_db

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.constants import LOG_SCHEMA_VERSION
from inspect_ai._util.content import Content, ContentImage, ContentText
from inspect_ai._util.hash import content_key
from inspect_ai._util.json import JsonChange
from inspect_ai.dataset._dataset import Sample
from inspect_ai.event._event import Event
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._score import ScoreEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._store import StoreEvent
from inspect_ai.log._condense import condense_sample
from inspect_ai.log._file import read_eval_log_async
from inspect_ai.log._log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalMetricDefinition,
    EvalPlan,
    EvalSample,
    EvalSampleSummary,
    EvalScorer,
    EvalSpec,
)
from inspect_ai.log._recorders.buffer.database import (
    SampleBufferDatabase,
    sync_to_filestore,
)
from inspect_ai.log._recorders.buffer.filestore import SampleBufferFilestore
from inspect_ai.log._recorders.eval import LogStart, ZipLogFile
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.log._recover import (
    RecoveryNotAvailable,
    recover_eval_log,
    recover_eval_log_async,
)
from inspect_ai.log._sentinel_stats import (
    SentinelEvalStats,
    SentinelStats,
    SentinelStepCounts,
)
from inspect_ai.log._transcript import Transcript, _transcript, init_transcript
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import get_model
from inspect_ai.model._model_output import ModelOutput, ModelUsage
from inspect_ai.scorer._metric import Score
from inspect_ai.util._store import store_changes


def _make_eval_spec(task: str = "e2e_test", num_samples: int = 6) -> EvalSpec:
    return EvalSpec(
        created=datetime.now(timezone.utc).isoformat(),
        task=task,
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=num_samples),
        config=EvalConfig(epochs=2),
    )


def _make_realistic_sample(
    id: int,
    epoch: int,
    system_prompt: str = "You are a helpful assistant.",
) -> EvalSample:
    """Create a realistic multi-turn sample with system prompt and tool-like interaction."""
    user1 = ChatMessageUser(content=f"Question {id}: What is {id}+{id}?")
    assistant1 = ChatMessageAssistant(
        content=f"Let me calculate that. {id}+{id} = {id * 2}"
    )
    user2 = ChatMessageUser(content="Are you sure?")
    assistant2 = ChatMessageAssistant(content=f"Yes, {id}+{id} = {id * 2}.")

    return EvalSample(
        id=id,
        epoch=epoch,
        input=f"Question {id}",
        target=str(id * 2),
        messages=[
            ChatMessageSystem(content=system_prompt),
            user1,
            assistant1,
            user2,
            assistant2,
        ],
        output=ModelOutput.from_content(
            model="mockllm/model", content=f"Yes, {id}+{id} = {id * 2}."
        ),
        scores={"accuracy": Score(value="C", answer=str(id * 2))},
        metadata={"difficulty": "easy"},
        model_usage={
            "mockllm/model": ModelUsage(
                input_tokens=50, output_tokens=20, total_tokens=70
            )
        },
        started_at=datetime.now(timezone.utc).isoformat(),
        completed_at=datetime.now(timezone.utc).isoformat(),
    )


def _simulate_crashed_buffer(buffer: SampleBufferDatabase) -> None:
    """Snapshot the buffer DB (incl. hot WAL) under a dead PID, simulating a crash."""
    simulate_crashed_buffer_db(buffer)


def _make_model_event(
    input_msgs: list[ChatMessage], output_content: str | list[Content]
) -> ModelEvent:
    return ModelEvent(
        model="mockllm/model",
        input=input_msgs,
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput.from_content(model="mockllm/model", content=output_content),
    )


async def test_e2e_recovery_with_recorder_created_eval() -> None:
    """End-to-end test using ZipLogFile to create a realistic crashed .eval.

    Simulates a crash by writing some samples via ZipLogFile (with flush)
    but never calling close/log_finish — leaving the file without header.json.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "realistic.eval")
            output_path = os.path.join(temp_dir, "realistic-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=3)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create the .eval file using ZipLogFile (realistic path)
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)

            # Write 3 samples across 2 epochs (flushed to disk)
            flushed_samples = [
                _make_realistic_sample(1, epoch=1),
                _make_realistic_sample(2, epoch=1),
                _make_realistic_sample(1, epoch=2),
            ]
            for sample in flushed_samples:
                await zip_log.buffer_sample(sample)
            await zip_log.write_buffered_samples()
            await zip_log.flush()

            # Simulate crash — do NOT call zip_log.close() or log_finish
            # This leaves the file without header.json

            # Create buffer DB with additional samples (unflushed at crash time)
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                # One completed sample in buffer
                started_summary = EvalSampleSummary(
                    id=3,
                    epoch=1,
                    input="Question 3",
                    target="6",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(started_summary)

                # Log realistic multi-turn events
                user1 = ChatMessageUser(content="Question 3: What is 3+3?")
                event1 = _make_model_event([user1], "Let me think... 3+3 = 6")
                buffer.log_events([SampleEvent(id=3, epoch=1, event=event1)])

                assistant1 = ChatMessageAssistant(content="Let me think... 3+3 = 6")
                user2 = ChatMessageUser(content="Are you sure?")
                event2 = _make_model_event([user1, assistant1, user2], "Yes, 3+3 = 6.")
                buffer.log_events([SampleEvent(id=3, epoch=1, event=event2)])

                completed_summary = EvalSampleSummary(
                    id=3,
                    epoch=1,
                    input="Question 3",
                    target="6",
                    scores={"accuracy": Score(value="C", answer="6")},
                    model_usage={
                        "mockllm/model": ModelUsage(
                            input_tokens=50, output_tokens=20, total_tokens=70
                        )
                    },
                    started_at=datetime.now(timezone.utc).isoformat(),
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.complete_sample(completed_summary, sample_metadata=None)

                # One in-progress sample in buffer (was running when crash happened)
                in_progress_summary = EvalSampleSummary(
                    id=2,
                    epoch=2,
                    input="Question 2",
                    target="4",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(in_progress_summary)
                partial_event = _make_model_event(
                    [ChatMessageUser(content="Question 2: What is 2+2?")],
                    "Let me think...",
                )
                buffer.log_events([SampleEvent(id=2, epoch=2, event=partial_event)])

                # Simulate crash (rename DB to dead PID)
                _simulate_crashed_buffer(buffer)

                # Recover
                log = await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )

                # Verify the recovered log
                assert log.status == "error"
                assert log.error is not None
                assert log.samples is not None
                # 3 flushed + 1 completed from buffer + 1 in-progress from buffer
                assert len(log.samples) == 5

                # Verify samples are sorted by epoch then id
                sample_keys = [(s.epoch, s.id) for s in log.samples]
                assert sample_keys == sorted(sample_keys)

                # Verify stats
                assert log.stats is not None
                assert "mockllm/model" in log.stats.model_usage

                # Read back from disk and verify round-trip
                read_log = await read_eval_log_async(output_path)
                assert read_log.status == "error"
                assert read_log.samples is not None
                assert len(read_log.samples) == 5

                # Verify flushed samples preserved their messages
                flushed_s1 = next(
                    s for s in read_log.samples if s.id == 1 and s.epoch == 1
                )
                assert len(flushed_s1.messages) == 5  # system + 2 user + 2 assistant
                assert flushed_s1.scores is not None
                assert flushed_s1.metadata.get("difficulty") == "easy"

                # Verify buffer-recovered completed sample has messages
                buffer_s3 = next(
                    s for s in read_log.samples if s.id == 3 and s.epoch == 1
                )
                assert len(buffer_s3.messages) > 0
                assert buffer_s3.scores is not None

                # Verify in-progress sample has cancellation error
                in_progress_s2 = next(
                    s for s in read_log.samples if s.id == 2 and s.epoch == 2
                )
                assert in_progress_s2.error is not None
                assert "CancelledError" in in_progress_s2.error.message
                assert in_progress_s2.scores is None
                assert len(in_progress_s2.messages) > 0  # partial messages preserved

            finally:
                buffer.cleanup()


def _sentinel_stats(rejected: int) -> dict[str, SentinelStats]:
    return {
        "guard": SentinelStats(
            steps={"tool_call": SentinelStepCounts(total=2, judged=2)},
            actions={"reject": rejected, "proceed": 2 - rejected},
        )
    }


async def test_e2e_recovery_adds_up_the_samples_sentinel_stats() -> None:
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "sentinel.eval")
            output_path = os.path.join(temp_dir, "sentinel-recovered.eval")
            eval_spec = _make_eval_spec(num_samples=3)
            log_start = LogStart(
                version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=EvalPlan()
            )

            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            for id, rejected in ((1, 1), (2, 0)):
                sample = _make_realistic_sample(id, epoch=1)
                sample.sentinel_stats = _sentinel_stats(rejected)
                await zip_log.buffer_sample(sample)
            await zip_log.write_buffered_samples()
            await zip_log.flush()

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                summary = EvalSampleSummary(
                    id=3,
                    epoch=1,
                    input="Question 3",
                    target="6",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(summary)
                buffer.log_events(
                    [
                        SampleEvent(
                            id=3,
                            epoch=1,
                            event=_make_model_event(
                                [ChatMessageUser(content="Question 3")], "6"
                            ),
                        )
                    ]
                )
                buffer.complete_sample(
                    summary.model_copy(
                        update={
                            "completed_at": datetime.now(timezone.utc).isoformat(),
                            "sentinel_stats": _sentinel_stats(2),
                        }
                    ),
                    sample_metadata=None,
                )
                _simulate_crashed_buffer(buffer)

                log = await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )

                expected = {
                    "guard": SentinelEvalStats(
                        steps={"tool_call": SentinelStepCounts(total=6, judged=6)},
                        actions={"reject": 3, "proceed": 3},
                        samples=3,
                    )
                }
                assert log.stats.sentinel_stats == expected
                read_log = await read_eval_log_async(output_path, header_only=True)
                assert read_log.stats.sentinel_stats == expected
            finally:
                buffer.cleanup()


async def test_e2e_recovery_multi_epoch_sorting() -> None:
    """Verify that multi-epoch samples are correctly sorted in recovered log."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "multiepoch.eval")
            output_path = os.path.join(temp_dir, "multiepoch-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=2)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create .eval with samples from different epochs
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)

            # Write out of order: epoch 2 before epoch 1
            samples = [
                _make_realistic_sample(2, epoch=2),
                _make_realistic_sample(1, epoch=2),
                _make_realistic_sample(2, epoch=1),
                _make_realistic_sample(1, epoch=1),
            ]
            for sample in samples:
                await zip_log.buffer_sample(sample)
            await zip_log.write_buffered_samples()
            await zip_log.flush()
            # Crash — no close

            # Create an empty buffer DB so recovery can proceed
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            _simulate_crashed_buffer(buffer)

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.samples is not None
            assert len(log.samples) == 4

            # Verify sorted by epoch first, then id
            sample_keys = [(s.epoch, s.id) for s in log.samples]
            assert sample_keys == sorted(sample_keys)


async def test_e2e_recovery_overwrite() -> None:
    """Test that --overwrite safely replaces the crashed log in-place.

    The source file must remain readable while the recovered file is being
    written (to a temp path), then moved over the original.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "overwrite.eval")

            eval_spec = _make_eval_spec(num_samples=4)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create .eval with flushed samples
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            for id in range(1, 4):
                await zip_log.buffer_sample(_make_realistic_sample(id, epoch=1))
            await zip_log.write_buffered_samples()
            await zip_log.flush()

            # Create buffer DB with one more completed sample
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                started = EvalSampleSummary(
                    id=4,
                    epoch=1,
                    input="Q4",
                    target="8",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(started)
                event = _make_model_event(
                    [ChatMessageUser(content="What is 4+4?")], "8"
                )
                buffer.log_events([SampleEvent(id=4, epoch=1, event=event)])
                completed = EvalSampleSummary(
                    id=4,
                    epoch=1,
                    input="Q4",
                    target="8",
                    scores={"accuracy": Score(value="C", answer="8")},
                    started_at=datetime.now(timezone.utc).isoformat(),
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.complete_sample(completed, sample_metadata=None)
                _simulate_crashed_buffer(buffer)

                # Recover with overwrite — should replace the original file
                log = await recover_eval_log_async(
                    eval_path, overwrite=True, cleanup=False, _db_dir=db_dir
                )

                assert log.status == "error"
                assert log.samples is not None
                assert len(log.samples) == 4

                # The original file should now be the recovered version
                read_log = await read_eval_log_async(eval_path)
                assert read_log.status == "error"
                assert read_log.samples is not None
                assert len(read_log.samples) == 4

                # The temp file should not exist
                temp_path = eval_path.replace(".eval", "-recovered.eval")
                assert not os.path.exists(temp_path)
            finally:
                buffer.cleanup()


def _lower_limit_once_written(
    monkeypatch: pytest.MonkeyPatch, env: str, value: str
) -> None:
    """Set a member size limit as soon as recovery has written its log."""
    from inspect_ai.log._recover import _api
    from inspect_ai.log._recover._write import (
        write_recovered_eval_log as original_write,
    )

    async def write_then_lower_limit(*args: Any, **kwargs: Any) -> EvalLog:
        log = await original_write(*args, **kwargs)
        monkeypatch.setenv(env, value)
        return log

    monkeypatch.setattr(_api, "write_recovered_eval_log", write_then_lower_limit)


async def _crashed_scored_log(eval_path: str, db_dir: str) -> SampleBufferDatabase:
    """A crashed log with one flushed, scored sample and one in its buffer."""
    eval_spec = _make_eval_spec(num_samples=2)
    eval_spec.config.epochs = 1
    eval_spec.scorers = [
        EvalScorer(
            name="match",
            metrics=[EvalMetricDefinition(name="inspect_ai/accuracy")],
            score_name="accuracy",
        )
    ]
    zip_log = ZipLogFile(eval_path)
    await zip_log.init(log_start=None, summary_counter=0, summaries=[])
    await zip_log.start(
        LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=EvalPlan())
    )
    await zip_log.buffer_sample(_make_realistic_sample(1, epoch=1))
    await zip_log.write_buffered_samples()
    await zip_log.flush()

    buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
    now = datetime.now(timezone.utc).isoformat()
    buffer.start_sample(
        EvalSampleSummary(id=2, epoch=1, input="Q2", target="4", started_at=now)
    )
    buffer.complete_sample(
        EvalSampleSummary(
            id=2,
            epoch=1,
            input="Q2",
            target="4",
            scores={"accuracy": Score(value="C", answer="4")},
            started_at=now,
            completed_at=now,
        ),
        sample_metadata=None,
    )
    _simulate_crashed_buffer(buffer)
    return buffer


async def test_e2e_recovery_overwrite_is_not_refused_for_its_own_reductions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overwrite recovery finishes whatever the summary limit is by then.

    The reductions are the ones recovery computed, so they are returned and
    the buffer is cleaned up; reading the recovered log is still refused.
    """
    from zipfile import ZipFile

    from inspect_ai.log._recorders.eval import (
        MAX_SUMMARY_SIZE_ENV,
        EvalLogMemberTooLarge,
    )

    _lower_limit_once_written(monkeypatch, MAX_SUMMARY_SIZE_ENV, "16")

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "scored.eval")
            buffer = await _crashed_scored_log(
                eval_path, os.path.join(temp_dir, "bufferdb")
            )
            try:
                log = await recover_eval_log_async(
                    eval_path,
                    overwrite=True,
                    cleanup=True,
                    _db_dir=os.path.join(temp_dir, "bufferdb"),
                )

                assert log.location == eval_path
                assert log.samples is not None and len(log.samples) == 2
                assert log.results is not None
                assert log.reductions is not None and len(log.reductions) == 1
                assert len(log.reductions[0].samples) == 2

                # the destination is the recovered log, and nothing is left over
                with ZipFile(eval_path) as zip:
                    assert zip.getinfo("reductions.json").file_size > 16
                assert not os.path.exists(eval_path.replace(".eval", "-recovered.eval"))
                assert not buffer.db_path.exists()
                with pytest.raises(EvalLogMemberTooLarge):
                    await read_eval_log_async(eval_path, header_only=True)
                monkeypatch.delenv(MAX_SUMMARY_SIZE_ENV)
                written = await read_eval_log_async(eval_path, header_only=True)
                assert written.reductions == log.reductions
            finally:
                buffer.cleanup()


async def test_e2e_recovery_overwrite_keeps_the_crashed_log_when_the_recovered_log_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovered log whose header the reader refuses does not replace the crashed log."""
    from inspect_ai.log._recorders.eval import (
        MAX_HEADER_SIZE_ENV,
        EvalLogMemberTooLarge,
    )

    _lower_limit_once_written(monkeypatch, MAX_HEADER_SIZE_ENV, "1")

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "refused.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = await _crashed_scored_log(eval_path, db_dir)
            crashed_bytes = Path(eval_path).read_bytes()
            try:
                with pytest.raises(EvalLogMemberTooLarge, match=MAX_HEADER_SIZE_ENV):
                    await recover_eval_log_async(
                        eval_path, overwrite=True, cleanup=True, _db_dir=db_dir
                    )

                # the crashed log and its buffer are as they were, and the
                # refused recovery is not left beside them
                assert Path(eval_path).read_bytes() == crashed_bytes
                assert buffer.db_path.exists()
                assert not os.path.exists(eval_path.replace(".eval", "-recovered.eval"))
            finally:
                buffer.cleanup()


async def test_recovery_reports_a_crashed_log_refused_for_size_as_such(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A size refusal is not reported as "nothing to recover"."""
    from inspect_ai.log._recorders.eval import (
        MAX_SUMMARY_SIZE_ENV,
        EvalLogMemberTooLarge,
    )

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "refused.eval")
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = await _crashed_scored_log(eval_path, db_dir)
            crashed_bytes = Path(eval_path).read_bytes()
            try:
                monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, "16")
                with pytest.raises(EvalLogMemberTooLarge, match=MAX_SUMMARY_SIZE_ENV):
                    await recover_eval_log_async(eval_path, _db_dir=db_dir)

                assert Path(eval_path).read_bytes() == crashed_bytes
                assert os.listdir(temp_dir).count("refused-recovered.eval") == 0
                assert buffer.db_path.exists()

                # nor is an invalid setting
                monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, "0")
                with pytest.raises(ValueError, match="must be a positive"):
                    await recover_eval_log_async(eval_path, _db_dir=db_dir)
            finally:
                buffer.cleanup()


async def test_e2e_recovery_overwrite_blocked_by_successful_sibling() -> None:
    """Test that overwrite is blocked when a successful sibling log exists.

    This protects eval-set directories, where mtime determines the "latest"
    log for a task. Overwriting a crashed log after a successful retry would
    otherwise make the errored log look newest.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            import json
            from zipfile import ZipFile

            from pydantic_core import to_jsonable_python

            from inspect_ai.log._log import EvalLog

            eval_path = os.path.join(temp_dir, "overwrite-blocked.eval")
            success_path = os.path.join(temp_dir, "successful.eval")

            # Mark the directory as an eval set and ensure both logs share a task id
            with open(os.path.join(temp_dir, ".eval-set-id"), "w") as f:
                f.write("test-eval-set")

            eval_spec = _make_eval_spec(num_samples=2).model_copy(
                update={"task_id": "shared-task-id"}
            )
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create a crashed log
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            await zip_log.flush()

            # Create a successful sibling log for the same task
            success_header = EvalLog(
                version=LOG_SCHEMA_VERSION,
                eval=eval_spec,
                plan=plan,
                status="success",
            )
            with ZipFile(success_path, "w") as zf:
                zf.writestr(
                    "_journal/start.json",
                    json.dumps(to_jsonable_python(log_start, exclude_none=True)),
                )
                zf.writestr(
                    "header.json",
                    json.dumps(to_jsonable_python(success_header, exclude_none=True)),
                )

            # Create buffer DB so recovery would otherwise be possible
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                started = EvalSampleSummary(
                    id=1,
                    epoch=1,
                    input="Q1",
                    target="2",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(started)
                event = _make_model_event(
                    [ChatMessageUser(content="What is 1+1?")], "2"
                )
                buffer.log_events([SampleEvent(id=1, epoch=1, event=event)])
                completed = EvalSampleSummary(
                    id=1,
                    epoch=1,
                    input="Q1",
                    target="2",
                    scores={"accuracy": Score(value="C", answer="2")},
                    started_at=datetime.now(timezone.utc).isoformat(),
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.complete_sample(completed, sample_metadata=None)
                _simulate_crashed_buffer(buffer)

                with pytest.raises(RecoveryNotAvailable, match="successful log"):
                    await recover_eval_log_async(
                        eval_path, overwrite=True, cleanup=False, _db_dir=db_dir
                    )

                # Recovery should fail before mutating the crashed log
                crashed_log = await read_eval_log_async(eval_path)
                assert crashed_log.status == "started"
                assert crashed_log.samples is not None
                assert len(crashed_log.samples) == 0

                temp_path = eval_path.replace(".eval", "-recovered.eval")
                assert not os.path.exists(temp_path)
            finally:
                buffer.cleanup()


async def test_e2e_recovery_crash_before_first_flush() -> None:
    """Test recovery when crash happens before any samples are flushed.

    The .eval file has start.json but no samples. All data comes from buffer DB.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "noflush.eval")
            output_path = os.path.join(temp_dir, "noflush-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=2)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create .eval with start.json only — no samples flushed
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            await zip_log.flush()
            # Crash — no samples ever flushed

            # All data in buffer DB
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                for id in [1, 2]:
                    started = EvalSampleSummary(
                        id=id,
                        epoch=1,
                        input=f"Question {id}",
                        target=str(id * 2),
                        started_at=datetime.now(timezone.utc).isoformat(),
                    )
                    buffer.start_sample(started)
                    event = _make_model_event(
                        [ChatMessageUser(content=f"What is {id}+{id}?")],
                        str(id * 2),
                    )
                    buffer.log_events([SampleEvent(id=id, epoch=1, event=event)])
                    completed = EvalSampleSummary(
                        id=id,
                        epoch=1,
                        input=f"Question {id}",
                        target=str(id * 2),
                        scores={"accuracy": Score(value="C", answer=str(id * 2))},
                        started_at=datetime.now(timezone.utc).isoformat(),
                        completed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    buffer.complete_sample(completed, sample_metadata=None)

                _simulate_crashed_buffer(buffer)

                log = await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )

                assert log.samples is not None
                assert len(log.samples) == 2
                assert all(s.scores is not None for s in log.samples)

                # Read back
                read_log = await read_eval_log_async(output_path)
                assert read_log.samples is not None
                assert len(read_log.samples) == 2
            finally:
                buffer.cleanup()


async def test_e2e_recovery_duplicate_samples_in_buffer_and_eval() -> None:
    """Test recovery when buffer DB has samples that were also flushed to .eval.

    This can happen if crash occurs between recorder.flush() and
    buffer_db.remove_samples() — the sample ends up in both places.
    Recovery should deduplicate, preferring the flushed version.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "dupes.eval")
            output_path = os.path.join(temp_dir, "dupes-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=2)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create .eval with sample 1 flushed
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            sample1 = _make_realistic_sample(1, epoch=1)
            await zip_log.buffer_sample(sample1)
            await zip_log.write_buffered_samples()
            await zip_log.flush()
            # Crash here — sample 1 is in .eval but NOT removed from buffer DB

            # Buffer DB still has sample 1 (wasn't cleaned up) plus sample 2
            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                for id in [1, 2]:
                    started = EvalSampleSummary(
                        id=id,
                        epoch=1,
                        input=f"Question {id}",
                        target=str(id * 2),
                        started_at=datetime.now(timezone.utc).isoformat(),
                    )
                    buffer.start_sample(started)
                    event = _make_model_event(
                        [ChatMessageUser(content=f"What is {id}+{id}?")],
                        str(id * 2),
                    )
                    buffer.log_events([SampleEvent(id=id, epoch=1, event=event)])
                    completed = EvalSampleSummary(
                        id=id,
                        epoch=1,
                        input=f"Question {id}",
                        target=str(id * 2),
                        scores={"accuracy": Score(value="C", answer=str(id * 2))},
                        started_at=datetime.now(timezone.utc).isoformat(),
                        completed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    buffer.complete_sample(completed, sample_metadata=None)

                _simulate_crashed_buffer(buffer)

                log = await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )

                assert log.samples is not None
                # Should have exactly 2 unique samples (sample 1 deduplicated)
                assert len(log.samples) == 2
                sample_keys = [(s.id, s.epoch) for s in log.samples]
                assert len(sample_keys) == len(set(sample_keys)), (
                    f"Duplicate samples found: {sample_keys}"
                )
            finally:
                buffer.cleanup()


async def test_e2e_recovery_multiple_flush_batches() -> None:
    """Realistic scenario: multiple flush batches with crash mid-batch.

    Simulates: batch 1 (samples 1,2) flushed, batch 2 (samples 3,4) flushed,
    samples 5,6 completed but not yet flushed (in buffer DB only),
    sample 7 in-progress at crash time.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "batched.eval")
            output_path = os.path.join(temp_dir, "batched-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=7)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Create .eval with two flush batches
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)

            # Batch 1
            for id in [1, 2]:
                await zip_log.buffer_sample(_make_realistic_sample(id, epoch=1))
            await zip_log.write_buffered_samples()
            await zip_log.flush()

            # Batch 2
            for id in [3, 4]:
                await zip_log.buffer_sample(_make_realistic_sample(id, epoch=1))
            await zip_log.write_buffered_samples()
            await zip_log.flush()

            # Crash — samples 5,6 completed but unflushed, sample 7 in-progress

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                # Completed but unflushed
                for id in [5, 6]:
                    started = EvalSampleSummary(
                        id=id,
                        epoch=1,
                        input=f"Q{id}",
                        target=str(id * 2),
                        started_at=datetime.now(timezone.utc).isoformat(),
                    )
                    buffer.start_sample(started)
                    event = _make_model_event(
                        [ChatMessageUser(content=f"What is {id}+{id}?")],
                        str(id * 2),
                    )
                    buffer.log_events([SampleEvent(id=id, epoch=1, event=event)])
                    completed = EvalSampleSummary(
                        id=id,
                        epoch=1,
                        input=f"Q{id}",
                        target=str(id * 2),
                        scores={"accuracy": Score(value="C", answer=str(id * 2))},
                        started_at=datetime.now(timezone.utc).isoformat(),
                        completed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    buffer.complete_sample(completed, sample_metadata=None)

                # In-progress at crash
                started = EvalSampleSummary(
                    id=7,
                    epoch=1,
                    input="Q7",
                    target="14",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(started)
                event = _make_model_event(
                    [ChatMessageUser(content="What is 7+7?")], "Let me think..."
                )
                buffer.log_events([SampleEvent(id=7, epoch=1, event=event)])

                _simulate_crashed_buffer(buffer)

                log = await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )

                assert log.samples is not None
                assert len(log.samples) == 7

                ids = sorted([s.id for s in log.samples])
                assert ids == [1, 2, 3, 4, 5, 6, 7]

                # In-progress sample has cancellation error
                s7 = next(s for s in log.samples if s.id == 7)
                assert s7.error is not None
                assert s7.scores is None

                # Flushed samples have full messages
                s1 = next(s for s in log.samples if s.id == 1)
                assert len(s1.messages) == 5
                assert s1.scores is not None

                # Round-trip
                read_log = await read_eval_log_async(output_path)
                assert read_log.samples is not None
                assert len(read_log.samples) == 7
            finally:
                buffer.cleanup()


async def test_e2e_recovery_sample_with_error() -> None:
    """Test recovery of a sample that had an error during execution.

    A sample can hit an error (e.g. model API failure) and still be
    logged with the error before the eval crashes.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "errored.eval")
            output_path = os.path.join(temp_dir, "errored-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=2)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            await zip_log.flush()

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                # Sample 1: completed with error
                started = EvalSampleSummary(
                    id=1,
                    epoch=1,
                    input="Q1",
                    target="2",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(started)
                event = _make_model_event(
                    [ChatMessageUser(content="What is 1+1?")], "Error occurred"
                )
                buffer.log_events([SampleEvent(id=1, epoch=1, event=event)])
                errored = EvalSampleSummary(
                    id=1,
                    epoch=1,
                    input="Q1",
                    target="2",
                    error="Model API rate limit exceeded",
                    started_at=datetime.now(timezone.utc).isoformat(),
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.complete_sample(errored, sample_metadata=None)

                # Sample 2: normal completed
                started2 = EvalSampleSummary(
                    id=2,
                    epoch=1,
                    input="Q2",
                    target="4",
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(started2)
                event2 = _make_model_event(
                    [ChatMessageUser(content="What is 2+2?")], "4"
                )
                buffer.log_events([SampleEvent(id=2, epoch=1, event=event2)])
                completed2 = EvalSampleSummary(
                    id=2,
                    epoch=1,
                    input="Q2",
                    target="4",
                    scores={"accuracy": Score(value="C", answer="4")},
                    started_at=datetime.now(timezone.utc).isoformat(),
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.complete_sample(completed2, sample_metadata=None)

                _simulate_crashed_buffer(buffer)

                log = await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )

                assert log.samples is not None
                assert len(log.samples) == 2

                # Errored sample preserved with error details
                s1 = next(s for s in log.samples if s.id == 1)
                assert s1.scores is None
                assert s1.error is not None
                assert "rate limit" in s1.error.message

                # Normal sample has scores
                s2 = next(s for s in log.samples if s.id == 2)
                assert s2.scores is not None

                read_log = await read_eval_log_async(output_path)
                assert read_log.samples is not None
                assert len(read_log.samples) == 2
            finally:
                buffer.cleanup()


async def test_e2e_recovery_only_flushed_no_buffer() -> None:
    """Recovery using realistic ZipLogFile with no buffer DB.

    Covers the case where the buffer DB was already cleaned up or never
    created (e.g. log_realtime=False).
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "flushed_only.eval")
            output_path = os.path.join(temp_dir, "flushed_only-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=3)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)

            for id in [1, 2, 3]:
                await zip_log.buffer_sample(_make_realistic_sample(id, epoch=1))
            await zip_log.write_buffered_samples()
            await zip_log.flush()
            # Crash — no buffer DB exists

            # No buffer DB — recovery raises RecoveryNotAvailable
            db_dir = os.path.join(temp_dir, "bufferdb")
            with pytest.raises(RecoveryNotAvailable):
                await recover_eval_log_async(
                    eval_path, output=output_path, _db_dir=db_dir
                )


def test_sync_recover_eval_log() -> None:
    """Test the synchronous recover_eval_log wrapper works end-to-end."""
    import json
    from unittest.mock import patch
    from zipfile import ZipFile

    from pydantic_core import to_jsonable_python

    from inspect_ai.log._recorders.buffer.database import resolve_db_dir

    def _to_json(obj: object) -> str:
        return json.dumps(to_jsonable_python(obj, exclude_none=True))

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "sync_test.eval")
        output_path = os.path.join(temp_dir, "sync_test-recovered.eval")
        db_dir = os.path.join(temp_dir, "bufferdb")

        eval_spec = _make_eval_spec(num_samples=2)
        plan = EvalPlan()
        log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

        # Create crashed .eval file directly (sync, no ZipLogFile needed)
        sample1 = _make_realistic_sample(1, epoch=1)
        with ZipFile(eval_path, "w") as zf:
            zf.writestr("_journal/start.json", _to_json(log_start))
            zf.writestr(
                f"samples/{sample1.id}_epoch_{sample1.epoch}.json",
                _to_json(sample1),
            )
            zf.writestr(
                "_journal/summaries/1.json",
                _to_json([sample1.summary()]),
            )

        # Create buffer DB with one additional sample
        buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
        started = EvalSampleSummary(
            id=2,
            epoch=1,
            input="Q2",
            target="4",
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        buffer.start_sample(started)
        event = _make_model_event([ChatMessageUser(content="What is 2+2?")], "4")
        buffer.log_events([SampleEvent(id=2, epoch=1, event=event)])
        completed = EvalSampleSummary(
            id=2,
            epoch=1,
            input="Q2",
            target="4",
            scores={"accuracy": Score(value="C", answer="4")},
            started_at=datetime.now(timezone.utc).isoformat(),
            completed_at=datetime.now(timezone.utc).isoformat(),
        )
        buffer.complete_sample(completed, sample_metadata=None)
        _simulate_crashed_buffer(buffer)

        # Patch resolve_db_dir so recovery finds the buffer DB in our temp dir
        real_resolve = resolve_db_dir
        with patch(
            "inspect_ai.log._recover._buffer.resolve_db_dir",
            lambda db_dir=None: real_resolve(
                Path(db_dir) if db_dir else Path(temp_dir) / "bufferdb"
            ),
        ):
            log = recover_eval_log(eval_path, output=output_path, cleanup=False)

        assert log.status == "error"
        assert log.samples is not None
        assert len(log.samples) == 2


async def test_streaming_recovery_synthesizes_uuid_for_in_progress_sample() -> None:
    """Filestore-based recovery synthesizes uuid for uuid-less in-progress samples.

    An in-progress sample whose buffer row has no uuid should still be
    recovered with a synthesized uuid.
    """
    import json
    from zipfile import ZipFile

    from pydantic_core import to_jsonable_python

    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._recorders.buffer.filestore import (
        Manifest,
        SampleManifest,
        Segment,
        segment_file_name,
        segment_name,
    )
    from inspect_ai.log._recorders.buffer.types import EventData, SampleData
    from inspect_ai.log._recorders.eval import LogStart

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "fs_recover.eval")
            output_path = os.path.join(temp_dir, "fs_recover-recovered.eval")

            eval_spec = _make_eval_spec(task="fs_uuid_test", num_samples=1)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            # Write a minimal crashed .eval file (no header.json)
            with ZipFile(eval_path, "w") as zf:
                zf.writestr(
                    "_journal/start.json",
                    json.dumps(to_jsonable_python(log_start, exclude_none=True)),
                )

            # Build a filestore buffer directory for this eval manually
            # (mirrors _create_filestore_fixture from test_recover_filestore.py)
            eval_name = os.path.splitext(os.path.basename(eval_path))[0]
            buffer_dir = os.path.join(temp_dir, ".buffer", eval_name)
            os.makedirs(buffer_dir, exist_ok=True)

            # Create an in-progress summary with uuid=None (legacy row)
            in_progress = EvalSampleSummary(
                id=42,
                epoch=1,
                input="Question 42",
                target="answer",
                description="Answer question 42.",
                started_at=datetime.now(timezone.utc).isoformat(),
                # uuid intentionally omitted — simulates old buffer rows
            )
            assert in_progress.uuid is None

            # Create a model event for this sample
            model_event = _make_model_event([ChatMessageUser(content="hi")], "hi back")
            event_dict = to_jsonable_python(
                model_event,
                exclude_none=True,
            )

            # Write one segment zip for the sample
            sample_data = SampleData(
                events=[
                    EventData(
                        id=1,
                        event_id="evt-1-0",
                        sample_id=str(in_progress.id),
                        epoch=in_progress.epoch,
                        event=event_dict,
                    )
                ],
                attachments=[],
            )
            seg_zip_path = os.path.join(buffer_dir, segment_name(1))
            with ZipFile(seg_zip_path, "w") as zf:
                zf.writestr(
                    segment_file_name(in_progress.id, in_progress.epoch),
                    json.dumps(to_jsonable_python(sample_data, exclude_none=True)),
                )

            # Write manifest listing this sample as in-progress (no completed_at)
            manifest = Manifest(
                samples=[
                    SampleManifest(
                        summary=in_progress,
                        segments=[1],
                    )
                ],
                segments=[Segment(id=1, last_event_id=1, last_attachment_id=0)],
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            # Recover — no SQLite DB; filestore fallback kicks in
            empty_db_dir = os.path.join(temp_dir, "empty_db_dir")
            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=empty_db_dir,
            )

            assert log.samples is not None
            assert len(log.samples) == 1

            recovered = await read_eval_log_async(output_path, resolve_attachments=True)
            assert recovered.samples is not None
            target = next(s for s in recovered.samples if s.id == 42 and s.epoch == 1)
            assert target.uuid is not None
            assert len(target.uuid) >= 20
            assert target.description == "Answer question 42."


async def test_recovery_preserves_uuid_from_in_progress_buffer_row() -> None:
    """If start_sample is given a uuid, recovery preserves it (no fallback fires)."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "uuid_roundtrip.eval")
            output_path = os.path.join(temp_dir, "uuid_roundtrip-recovered.eval")

            eval_spec = _make_eval_spec(num_samples=1)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(log_start)
            await zip_log.flush()

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            try:
                expected_uuid = "myStateUUID0123456789a"
                in_progress = EvalSampleSummary(
                    id=7,
                    epoch=1,
                    input="Q7",
                    target="A7",
                    uuid=expected_uuid,
                    started_at=datetime.now(timezone.utc).isoformat(),
                )
                buffer.start_sample(in_progress)
                buffer.log_events(
                    [
                        SampleEvent(
                            id=7,
                            epoch=1,
                            event=_make_model_event(
                                [ChatMessageUser(content="Q7")], "A7"
                            ),
                        )
                    ]
                )
                _simulate_crashed_buffer(buffer)

                await recover_eval_log_async(
                    eval_path, output=output_path, cleanup=False, _db_dir=db_dir
                )
            finally:
                buffer.cleanup()

            recovered = await read_eval_log_async(output_path, resolve_attachments=True)
            assert recovered.samples is not None
            target = next(s for s in recovered.samples if s.id == 7 and s.epoch == 1)
            assert target.uuid == expected_uuid


async def test_streaming_recovery_output_message_stays_inline_in_messages() -> None:
    """Long output message content must stay inline in recovered sample.messages.

    _write_sample_streaming walks ModelEvent.output through condense_event
    (events_context) and separately walks accumulated messages through
    walk_chat_messages (messages_context). The output choice message ends up
    in both walks because MessageAccumulator.result() appends it to messages.

    If the two walks shared a WalkContext cache, the events walk (which uses
    events_fn -- pooling text >100 chars as attachment refs) would cache the
    rewritten message, and the subsequent messages walk would hit that cache
    entry and return the attachment ref instead of the original inline content.
    The split into events_context/messages_context prevents this; this test
    would FAIL if the split were reverted to a single shared context.
    """
    import json
    from zipfile import ZipFile

    from pydantic_core import to_jsonable_python

    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._condense import ATTACHMENT_PROTOCOL
    from inspect_ai.log._recorders.buffer.filestore import (
        Manifest,
        SampleManifest,
        Segment,
        segment_file_name,
        segment_name,
    )
    from inspect_ai.log._recorders.buffer.types import EventData, SampleData
    from inspect_ai.log._recorders.eval import LogStart

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "ctx_split.eval")
            output_path = os.path.join(temp_dir, "ctx_split-recovered.eval")

            eval_spec = _make_eval_spec(task="ctx_split_test", num_samples=1)
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

            with ZipFile(eval_path, "w") as zf:
                zf.writestr(
                    "_journal/start.json",
                    json.dumps(to_jsonable_python(log_start, exclude_none=True)),
                )

            eval_name = os.path.splitext(os.path.basename(eval_path))[0]
            buffer_dir = os.path.join(temp_dir, ".buffer", eval_name)
            os.makedirs(buffer_dir, exist_ok=True)

            # Long assistant reply: >100 chars so events_fn pools it as attachment.
            # The same message (by object identity -- ModelOutput.message is a
            # ChatMessageAssistant created once at construction time) will also
            # appear in MessageAccumulator.result() messages.
            long_reply = "assistant long reply " * 10  # 210 chars > 100-char threshold
            model_event = ModelEvent(
                model="mockllm/model",
                input=[ChatMessageUser(content="hi")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput.from_content(
                    model="mockllm/model", content=long_reply
                ),
            )
            event_dict = to_jsonable_python(model_event, exclude_none=True)

            summary = EvalSampleSummary(
                id=99,
                epoch=1,
                input="hi",
                target="reply",
                started_at=datetime.now(timezone.utc).isoformat(),
                completed_at=datetime.now(timezone.utc).isoformat(),
            )

            sample_data = SampleData(
                events=[
                    EventData(
                        id=1,
                        event_id="evt-1-0",
                        sample_id=str(summary.id),
                        epoch=summary.epoch,
                        event=event_dict,
                    )
                ],
                attachments=[],
            )
            seg_zip_path = os.path.join(buffer_dir, segment_name(1))
            with ZipFile(seg_zip_path, "w") as zf:
                zf.writestr(
                    segment_file_name(summary.id, summary.epoch),
                    json.dumps(to_jsonable_python(sample_data, exclude_none=True)),
                )

            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=[Segment(id=1, last_event_id=1, last_attachment_id=0)],
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            empty_db_dir = os.path.join(temp_dir, "empty_db_dir")
            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=empty_db_dir
            )

            # Read without resolving attachments so we can inspect the raw content.
            recovered = await read_eval_log_async(
                output_path, resolve_attachments=False
            )
            assert recovered.samples is not None
            sample = next(s for s in recovered.samples if s.id == 99 and s.epoch == 1)

            # messages side: the assistant reply must be the original long text,
            # NOT an attachment:// reference (proves messages_context is separate).
            assistant_msgs = [
                m for m in sample.messages if isinstance(m, ChatMessageAssistant)
            ]
            assert len(assistant_msgs) >= 1
            assistant_content = assistant_msgs[-1].content
            assert isinstance(assistant_content, str), (
                f"Expected str content in messages, got {type(assistant_content)}"
            )
            assert not assistant_content.startswith(ATTACHMENT_PROTOCOL), (
                "messages walk leaked attachment ref from events walk: "
                f"content={assistant_content!r}"
            )
            assert assistant_content == long_reply

            # events side: the same long content must have become an attachment ref,
            # proving the events walk DID run with the attachment-creating fn.
            # The condensed event's output choice message content is the ref.
            model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
            assert len(model_events) >= 1
            output_content = model_events[-1].output.choices[0].message.content
            assert isinstance(output_content, str)
            assert output_content.startswith(ATTACHMENT_PROTOCOL), (
                "events walk did not pool long output content as attachment: "
                f"content={output_content!r}"
            )


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_restores_full_input_target_and_scores(
    buffer_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed but unflushed sample is rebuilt from its events.

    The buffered summary is thinned (images dropped, long text truncated, score
    answer/explanation/metadata shortened), so recovering from it would lose
    data a normal run keeps.
    """
    png = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlE"
        "QVR4nGNgAAAAAgABVKJPXQAAAABJRU5ErkJggg=="
    )
    sample = Sample(
        id="s1",
        input=[
            ChatMessageUser(
                content=[ContentText(text="T" * 6000), ContentImage(image=png)]
            )
        ],
        target="X" * 6000,
        choices=["yes", "no"],
    )
    score = Score(
        value=1.0,
        answer="A" * 3000,
        explanation="word " * 400,
        metadata={"grading": "G" * 2000},
    )
    started_at = datetime.now(timezone.utc).isoformat()
    completed = EvalSampleSummary(
        id="s1",
        epoch=1,
        input=sample.input,
        target=sample.target,
        choices=sample.choices,
        scores={"long_scorer": score},
        started_at=started_at,
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    assert completed.scores is not None
    assert completed.scores["long_scorer"].answer != score.answer  # thinned

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "thinned.eval")
            output_path = os.path.join(temp_dir, "thinned-recovered.eval")
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(
                LogStart(
                    version=LOG_SCHEMA_VERSION,
                    eval=_make_eval_spec(num_samples=1),
                    plan=EvalPlan(),
                )
            )
            await zip_log.flush()

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            buffer.start_sample(
                EvalSampleSummary(
                    id="s1",
                    epoch=1,
                    input=sample.input,
                    target=sample.target,
                    choices=sample.choices,
                    started_at=started_at,
                )
            )
            buffer.log_events(
                [
                    SampleEvent(
                        id="s1", epoch=1, event=SampleInitEvent(sample=sample, state={})
                    ),
                    SampleEvent(
                        id="s1",
                        epoch=1,
                        event=ScoreEvent(
                            score=score, target=sample.target, scorer="long_scorer"
                        ),
                    ),
                    # an intermediate score is not the sample's score
                    SampleEvent(
                        id="s1",
                        epoch=1,
                        event=ScoreEvent(
                            score=Score(value=0.0),
                            intermediate=True,
                            scorer="long_scorer",
                        ),
                    ),
                ]
            )
            buffer.complete_sample(completed, sample_metadata=None)

            if buffer_kind == "filestore":
                sync_to_filestore(buffer, SampleBufferFilestore(eval_path, create=True))
                db_dir = os.path.join(temp_dir, "empty_db_dir")
            else:
                _simulate_crashed_buffer(buffer)

            from inspect_ai._eval.task import results as results_module

            metric_scores: list[Score] = []
            original_eval_results = results_module.eval_results

            def capture_eval_results(*args: Any, **kwargs: Any) -> Any:
                metric_scores.extend(s["long_scorer"].score for s in kwargs["scores"])
                return original_eval_results(*args, **kwargs)

            monkeypatch.setattr(results_module, "eval_results", capture_eval_results)

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )
            assert metric_scores == [score]

            # long input text stays inline, as in a normal run's log
            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            input = recovered.samples[0].input
            assert isinstance(input, list)
            assert isinstance(input[0].content, list)
            assert input[0].content[0] == ContentText(text="T" * 6000)

            recovered = await read_eval_log_async(output_path, resolve_attachments=True)
            assert recovered.samples is not None
            recovered_sample = recovered.samples[0]
            assert recovered_sample.input == sample.input
            assert recovered_sample.target == sample.target
            assert recovered_sample.choices == sample.choices
            assert recovered_sample.scores == {"long_scorer": score}


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_metrics_use_final_metadata(
    buffer_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovered metrics see the final metadata, as the run's metrics did.

    The solver changed the metadata that a grouped() or cluster key reads.
    """
    from inspect_ai._eval.task import results as results_module

    metric_metadata: dict[str, dict[str, Any] | None] = {}
    original_eval_results = results_module.eval_results

    def capture_eval_results(*args: Any, **kwargs: Any) -> Any:
        for scores in kwargs["scores"]:
            sample_score = scores["sc"]
            metric_metadata[str(sample_score.sample_id)] = sample_score.sample_metadata
        return original_eval_results(*args, **kwargs)

    monkeypatch.setattr(results_module, "eval_results", capture_eval_results)

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "metadata.eval")
            output_path = os.path.join(temp_dir, "metadata-recovered.eval")
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(
                LogStart(
                    version=LOG_SCHEMA_VERSION,
                    eval=_make_eval_spec(num_samples=2),
                    plan=EvalPlan(),
                )
            )
            await zip_log.flush()

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            for sample_id, category, value in [("a", "x", "C"), ("b", "y", "I")]:
                sample = Sample(
                    id=sample_id, input="q", metadata={"category": category}
                )
                started = datetime.now(timezone.utc)
                buffer.start_sample(
                    EvalSampleSummary(
                        id=sample_id,
                        epoch=1,
                        input="q",
                        target="",
                        started_at=started.isoformat(),
                    )
                )
                buffer.log_events(
                    [
                        SampleEvent(
                            id=sample_id,
                            epoch=1,
                            event=SampleInitEvent(sample=sample, state={}),
                        ),
                        SampleEvent(
                            id=sample_id,
                            epoch=1,
                            event=ScoreEvent(
                                score=Score(value=value), scorer="sc", scorer_args={}
                            ),
                        ),
                    ]
                )
                buffer.complete_sample(
                    EvalSampleSummary(
                        id=sample_id,
                        epoch=1,
                        input="q",
                        target="",
                        scores={"sc": Score(value=value)},
                        started_at=started.isoformat(),
                        completed_at=(started + timedelta(seconds=1)).isoformat(),
                    ),
                    sample_metadata={"category": "relabelled"},
                )

            if buffer_kind == "filestore":
                sync_to_filestore(buffer, SampleBufferFilestore(eval_path, create=True))
                db_dir = os.path.join(temp_dir, "empty_db_dir")
            else:
                _simulate_crashed_buffer(buffer)

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert metric_metadata == {
                "a": {"category": "relabelled"},
                "b": {"category": "relabelled"},
            }
            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert [s.metadata for s in recovered.samples] == [
                {"category": "relabelled"},
                {"category": "relabelled"},
            ]


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_keeps_messages_and_output_inline(buffer_kind: str) -> None:
    """Recovered messages and output match a normal run's log.

    The buffer condenses long text and images in model events into
    attachments; a normal run's log keeps message text and the whole output,
    images included, inline, and turns only message images into attachments.
    """
    png = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlE"
        "QVR4nGNgAAAAAgABVKJPXQAAAABJRU5ErkJggg=="
    )
    user = ChatMessageUser(
        content=[ContentText(text="Q" * 2000), ContentImage(image=png)]
    )
    model_event = _make_model_event(
        [user], [ContentText(text="R" * 2000), ContentImage(image=png)]
    )
    started_at = datetime.now(timezone.utc).isoformat()
    summary = EvalSampleSummary(
        id="s1", epoch=1, input="hi", target="reply", started_at=started_at
    )
    # what a normal run writes for this sample
    expected = condense_sample(
        EvalSample(
            id="s1",
            epoch=1,
            input="hi",
            target="reply",
            messages=[user, model_event.output.message],
            output=model_event.output,
        )
    )

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "inline.eval")
            output_path = os.path.join(temp_dir, "inline-recovered.eval")
            zip_log = ZipLogFile(eval_path)
            await zip_log.init(log_start=None, summary_counter=0, summaries=[])
            await zip_log.start(
                LogStart(
                    version=LOG_SCHEMA_VERSION,
                    eval=_make_eval_spec(num_samples=1),
                    plan=EvalPlan(),
                )
            )
            await zip_log.flush()

            db_dir = os.path.join(temp_dir, "bufferdb")
            buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
            buffer.start_sample(summary)
            buffer.log_events([SampleEvent(id="s1", epoch=1, event=model_event)])
            buffer.complete_sample(
                summary.model_copy(
                    update={"completed_at": datetime.now(timezone.utc).isoformat()}
                ),
                sample_metadata=None,
            )

            if buffer_kind == "filestore":
                sync_to_filestore(buffer, SampleBufferFilestore(eval_path, create=True))
                db_dir = os.path.join(temp_dir, "empty_db_dir")
            else:
                _simulate_crashed_buffer(buffer)

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            recovered = await read_eval_log_async(
                output_path, resolve_attachments=False
            )
            assert recovered.samples is not None
            recovered_sample = recovered.samples[0]
            assert recovered_sample.messages == expected.messages
            assert recovered_sample.output == expected.output
            assert expected.attachments.items() <= recovered_sample.attachments.items()


def _store_span(id: str, before: dict[str, Any], after: dict[str, Any]) -> list[Any]:
    """A top-level span holding the StoreEvent for its store changes."""
    return [
        SpanBeginEvent(id=id, name=id),
        StoreEvent(changes=store_changes(before, after) or [], span_id=id),
        SpanEndEvent(id=id),
    ]


async def _recover_sample(
    buffer_kind: str,
    events: list[Any],
    temp_dir: str,
    *,
    completed: bool = True,
    complete_kwargs: dict[str, Any] | None = None,
    before_crash: Callable[[SampleBufferDatabase], None] | None = None,
    call_attachments: dict[str, str] | None = None,
    input: str | list[ChatMessage] = "hi",
) -> str:
    """Buffer a sample with `events`, crash, recover; the output path.

    `complete_kwargs` are the keyword arguments to `complete_sample` (by
    default no metadata). `call_attachments` are what the events' model
    calls reference. `input` is the buffered summary's input.
    """
    eval_path = os.path.join(temp_dir, "store.eval")
    output_path = os.path.join(temp_dir, "store-recovered.eval")
    zip_log = ZipLogFile(eval_path)
    await zip_log.init(log_start=None, summary_counter=0, summaries=[])
    await zip_log.start(
        LogStart(
            version=LOG_SCHEMA_VERSION,
            eval=_make_eval_spec(num_samples=1),
            plan=EvalPlan(),
        )
    )
    await zip_log.flush()

    summary = EvalSampleSummary(
        id="s1",
        epoch=1,
        input=input,
        target="reply",
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    db_dir = os.path.join(temp_dir, "bufferdb")
    buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
    buffer.start_sample(summary)
    if events:
        buffer.log_events(
            [SampleEvent(id="s1", epoch=1, event=event) for event in events],
            call_attachments,
        )
    if completed:
        buffer.complete_sample(
            summary.model_copy(
                update={"completed_at": datetime.now(timezone.utc).isoformat()}
            ),
            **(complete_kwargs or {"sample_metadata": None}),
        )
    if before_crash is not None:
        before_crash(buffer)

    if buffer_kind == "filestore":
        sync_to_filestore(buffer, SampleBufferFilestore(eval_path, create=True))
        db_dir = os.path.join(temp_dir, "empty_db_dir")
    else:
        _simulate_crashed_buffer(buffer)

    await recover_eval_log_async(
        eval_path, output=output_path, cleanup=False, _db_dir=db_dir
    )
    return output_path


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_restores_store(buffer_kind: str) -> None:
    """A completed but unflushed sample's store is replayed from its StoreEvents."""
    solved = {
        "answer_key": {"id": "s1", "values": [1, 2, None]},
        # long enough for the buffer to condense it into an attachment
        "long": "L" * 5000,
        "tmp": 1,
    }
    # nested changes, which replay must not apply to the earlier event's value
    scored = {
        "answer_key": {"id": "s1-scored", "values": [1, 2, None, 3]},
        "long": solved["long"],
        "scored": True,
    }
    events = _store_span("solvers", {}, solved) + _store_span("scorers", solved, scored)
    store_events = [event for event in events if isinstance(event, StoreEvent)]

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(buffer_kind, events, temp_dir)

            # the store stays inline, as in a normal run's log
            recovered = await read_eval_log_async(
                output_path, resolve_attachments=False
            )
            assert recovered.samples is not None
            assert recovered.samples[0].store == scored

            recovered = await read_eval_log_async(output_path, resolve_attachments=True)
            assert recovered.samples is not None
            recovered_store_events = [
                event
                for event in recovered.samples[0].events
                if isinstance(event, StoreEvent)
            ]
            assert [event.changes for event in recovered_store_events] == [
                event.changes for event in store_events
            ]


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_store_from_a_buffer_without_the_store(buffer_kind: str) -> None:
    """A buffer from a version that didn't keep the store falls back to replay."""
    import sqlite3

    def drop_store_columns(buffer: SampleBufferDatabase) -> None:
        with sqlite3.connect(buffer.db_path) as conn:
            conn.execute("ALTER TABLE samples DROP COLUMN sample_store")
            conn.execute("ALTER TABLE samples DROP COLUMN sample_store_hash")

    events = _store_span("solvers", {}, {"a": 1})

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(
                buffer_kind,
                events,
                temp_dir,
                complete_kwargs={"sample_metadata": None, "sample_store": {"b": 2}},
                before_crash=drop_store_columns,
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].store == {"a": 1}


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_store_changes_that_dont_replay(
    buffer_kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A sample whose store changes don't replay is recovered with an empty store."""
    events = _store_span("solvers", {}, {"a": 1}) + [
        SpanBeginEvent(id="scorers", name="scorers"),
        # older versions could record moves that don't replay
        StoreEvent(
            changes=[
                JsonChange.model_validate(
                    {"op": "move", "from": "/missing", "path": "/b"}
                )
            ],
            span_id="scorers",
        ),
        SpanEndEvent(id="scorers"),
    ]

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(buffer_kind, events, temp_dir)

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].store == {}
            assert "Could not replay the store changes of sample s1" in caplog.text


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_store_with_interim_scoring(buffer_kind: str) -> None:
    """An interim scorer's span overlapping `solvers` isn't replayed twice.

    The control channel scores a live sample in a fresh context, so a span
    the scorer opens is top-level; the `solvers` StoreEvent already includes
    its writes.
    """
    begin = {"items": ["begin"]}
    interim = {"items": ["begin", "interim"]}
    solved = {"items": ["begin", "interim", "solver"]}
    events = _store_span("init", {}, begin) + [
        SpanBeginEvent(id="solvers", name="solvers"),
        *_store_span("interim", begin, interim),
        StoreEvent(changes=store_changes(begin, solved) or [], span_id="solvers"),
        SpanEndEvent(id="solvers"),
    ]

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(buffer_kind, events, temp_dir)

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].store == solved


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_store_of_in_progress_sample(buffer_kind: str) -> None:
    """An in-progress sample's store comes from the top-level spans that ended."""
    events = _store_span("init", {}, {"a": 1}) + [
        SpanBeginEvent(id="solvers", name="solvers"),
        SpanBeginEvent(id="agent", parent_id="solvers", name="agent"),
        StoreEvent(
            changes=store_changes({"a": 1}, {"a": 2, "b": 3}) or [], span_id="agent"
        ),
        SpanEndEvent(id="agent"),
    ]

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(
                buffer_kind, events, temp_dir, completed=False
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].error is not None
            assert recovered.samples[0].store == {"a": 1}


class _BufferCapture(NamedTuple):
    events: list[Any]
    """The events the run handed the sample buffer."""

    complete_kwargs: dict[str, Any]
    """The keyword arguments the run completed the buffered sample with."""

    call_attachments: dict[str, str]
    """The attachments the run handed the sample buffer with the events."""


def _capture_buffer(monkeypatch: pytest.MonkeyPatch) -> _BufferCapture:
    """Record what a run hands the sample buffer, to buffer it again for recovery."""
    from inspect_ai._eval.task.log import TaskLogger

    capture = _BufferCapture(events=[], complete_kwargs={}, call_attachments={})
    log_sample_event = TaskLogger.log_sample_event
    complete_sample = SampleBufferDatabase.complete_sample

    def spy_event(
        self: TaskLogger,
        id: str | int,
        epoch: int,
        event: Any,
        call_attachments: Mapping[str, str],
    ) -> None:
        capture.events.append(event)
        capture.call_attachments.update(call_attachments)
        log_sample_event(self, id, epoch, event, call_attachments)

    def spy_complete(
        self: SampleBufferDatabase, summary: EvalSampleSummary, **kwargs: Any
    ) -> None:
        capture.complete_kwargs.update(kwargs)
        complete_sample(self, summary, **kwargs)

    monkeypatch.setattr(TaskLogger, "log_sample_event", spy_event)
    monkeypatch.setattr(SampleBufferDatabase, "complete_sample", spy_complete)
    return capture


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
@pytest.mark.parametrize(
    "case",
    [
        "returns_fork",
        "returns_forked_chain",
        "returns_copy",
        "cleanup",
        "cleanup_failed",
    ],
)
async def test_recovery_store_is_the_final_store(
    buffer_kind: str, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed sample recovers the store its log has, however it was written.

    A solver that returns a fork or a copy of its state hands back a store no
    span tracked, and task cleanup runs after the spans close.
    """
    from copy import deepcopy

    from inspect_ai import Task, eval_async
    from inspect_ai.scorer import match
    from inspect_ai.solver import Generate, TaskState, chain, fork, solver
    from inspect_ai.util import store

    @solver
    def answers() -> Any:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            store().set("selected_answer", "from fork")
            return state

        return solve

    @solver
    def solves() -> Any:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if case == "returns_fork":
                return await fork(state, answers())
            if case == "returns_forked_chain":
                return await fork(state, chain(answers()))
            if case == "returns_copy":
                copied = deepcopy(state)
                copied.store.set("selected_answer", "from copy")
                return copied
            store().set("temporary", "scratch")
            if case == "cleanup_failed":
                raise RuntimeError("The sample fails.")
            return state

        return solve

    async def cleanup(state: TaskState) -> None:
        if state.store.get("temporary") is not None:
            state.store.delete("temporary")
            state.store.set("artifact", "submission.tar.gz")

    buffered = _capture_buffer(monkeypatch)
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            [log] = await eval_async(
                Task(
                    dataset=[Sample(id="s1", input="hi", target="reply")],
                    solver=solves(),
                    scorer=match(),
                    cleanup=cleanup,
                ),
                model="mockllm/model",
                log_dir=os.path.join(temp_dir, "logs"),
            )
            assert log.samples is not None
            logged = log.samples[0].store
            assert (
                logged
                == {
                    "returns_fork": {"selected_answer": "from fork"},
                    "returns_forked_chain": {"selected_answer": "from fork"},
                    "returns_copy": {"selected_answer": "from copy"},
                    "cleanup": {"artifact": "submission.tar.gz"},
                    "cleanup_failed": {"artifact": "submission.tar.gz"},
                }[case]
            )

            output_path = await _recover_sample(
                buffer_kind,
                buffered.events,
                temp_dir,
                complete_kwargs=buffered.complete_kwargs,
                call_attachments=buffered.call_attachments,
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].store == logged


@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
@pytest.mark.parametrize("case", ["copied", "copy_failed", "sample_failed"])
async def test_recovery_store_keeps_sidecar_monitor_state(
    buffer_kind: str, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monitor state copied from a sentinel sidecar outside any span is recovered.

    Final scoring copies it between `solvers` and `scorers`, and a failed
    sample saves it after both, so no span's StoreEvent has it; recovery must
    still restore the store the log has, including a failed copy's marker.
    """
    from test_helpers.stand_in_sidecar import StandInSidecar

    from inspect_ai import Task, eval_async
    from inspect_ai._sentinel._sidecar._state import monitor_state_missing
    from inspect_ai.model import get_model
    from inspect_ai.scorer import match
    from inspect_ai.solver import Generate, TaskState, generate, solver
    from inspect_ai.util._store import Store

    for name in ["ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"]:
        monkeypatch.delenv(name, raising=False)

    def sample_result(params: dict[str, Any]) -> dict[str, Any]:
        if case == "copy_failed":
            return {"error": {"code": -32002, "message": "nothing for the sample"}}
        return {
            "sample_uuid": params["sample_uuid"],
            "outcome": "proceed",
            "store": {"Tally:lookups": 2},
        }

    stand_in = StandInSidecar(methods={"sample_result": sample_result})

    buffered = _capture_buffer(monkeypatch)

    @solver
    def calls_and_fails() -> Any:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await generate(state)
            raise RuntimeError("The sample fails.")

        return solve

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            [log] = await eval_async(
                Task(
                    dataset=[Sample(id="s1", input="Hi.", target="Sunny.")],
                    solver=calls_and_fails() if case == "sample_failed" else generate(),
                    scorer=match(),
                ),
                model=get_model(
                    "anthropic/claude-haiku-4-5",
                    base_url="http://proxy.test",
                    api_key="test-key",
                    memoize=False,
                    http_client=stand_in.http_client(),
                ),
                sentinel_proxy="auto",
                log_dir=os.path.join(temp_dir, "logs"),
            )
            assert log.samples is not None
            logged = log.samples[0].store
            assert ("Tally:lookups" in logged) == (case != "copy_failed")
            assert (monitor_state_missing(Store(logged)) is None) == (
                case != "copy_failed"
            )

            output_path = await _recover_sample(
                buffer_kind,
                buffered.events,
                temp_dir,
                complete_kwargs=buffered.complete_kwargs,
                call_attachments=buffered.call_attachments,
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].store == logged


@pytest.mark.parametrize("input_kind", ["messages", "string"])
@pytest.mark.parametrize("protocol", ["attachment://", "tc://"])
@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_keeps_literal_reference_text(
    buffer_kind: str, protocol: str, input_kind: str
) -> None:
    """A recovered sample reads text that names one of its attachments as written.

    The buffer is given the events as a run's transcript gives them, with
    the model call condensed, and recovery rebuilds the sample's input from
    its `SampleInitEvent` and its call from the buffered call.
    """
    prompt = "You are a careful assistant who answers in full. " * 4
    literal = f"{protocol}{content_key(prompt)}"
    input: list[ChatMessage] = [
        ChatMessageSystem(content=prompt),
        ChatMessageUser(content=literal),
    ]
    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", literal)],
        memoize=False,
    )
    events: list[Event] = []
    call_attachments: dict[str, str] = {}

    def buffered(event: Event, attachments: Mapping[str, str]) -> None:
        events.append(event.model_copy(deep=True))
        call_attachments.update(attachments)

    transcript = Transcript(log_model_api=True)
    transcript._subscribe_store(buffered)
    token = _transcript.set(None)
    try:
        init_transcript(transcript)
        sample_input = input if input_kind == "messages" else literal
        transcript._event(
            SampleInitEvent(
                sample=Sample(id="s1", input=sample_input, target="t"), state={}
            )
        )
        await model.generate(input)
    finally:
        _transcript.reset(token)
    assert call_attachments[content_key(prompt)] == prompt

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(
                buffer_kind, events, temp_dir, call_attachments=call_attachments
            )
            recovered = await read_eval_log_async(output_path, resolve_attachments=True)

    assert recovered.samples is not None
    sample = recovered.samples[0]
    if input_kind == "messages":
        assert isinstance(sample.input, list)
        assert [message.text for message in sample.input] == [prompt, literal]
    else:
        assert sample.input == literal
    assert [message.text for message in sample.messages] == [prompt, literal, literal]
    assert sample.output.message.text == literal
    [model_event] = [e for e in sample.events if isinstance(e, ModelEvent)]
    assert [message.text for message in model_event.input] == [prompt, literal]
    assert model_event.output.message.text == literal
    assert model_event.call is not None
    request_messages = model_event.call.request["messages"]
    assert isinstance(request_messages, list)
    assert [
        message["content"] for message in request_messages if isinstance(message, dict)
    ] == [prompt, literal]
    assert model_event.call.response == {"content": literal}


@pytest.mark.parametrize("protocol", ["attachment://", "tc://"])
@pytest.mark.parametrize("buffer_kind", ["database", "filestore"])
async def test_recovery_keeps_literal_reference_text_in_summary_input(
    buffer_kind: str, protocol: str
) -> None:
    """A sample interrupted before it recorded its `SampleInitEvent` keeps literal input text.

    A run opens the buffered sample before it loads the input's media and
    records the event, so recovery takes the input from the buffered summary.
    """
    prompt = "You are a careful assistant who answers in full. " * 4
    literal = f"{protocol}{content_key(prompt)}"

    def assert_prompt_pooled(buffer: SampleBufferDatabase) -> None:
        import sqlite3

        with sqlite3.connect(buffer.db_path) as conn:
            rows = conn.execute(
                "SELECT content FROM attachments WHERE sample_id = ? AND hash = ?",
                ("s1", content_key(prompt)),
            ).fetchall()
        assert rows == [(prompt,)]

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = await _recover_sample(
                buffer_kind,
                [],
                temp_dir,
                completed=False,
                input=[
                    ChatMessageSystem(content=prompt),
                    ChatMessageUser(content=literal),
                ],
                before_crash=assert_prompt_pooled,
            )
            recovered = await read_eval_log_async(output_path, resolve_attachments=True)

    assert recovered.samples is not None
    sample = recovered.samples[0]
    assert sample.error is not None
    assert isinstance(sample.input, list)
    # the prompt was pooled in the buffer as a genuine reference
    assert [message.text for message in sample.input] == [prompt, literal]
