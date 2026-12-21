"""Tests for filestore-based eval log recovery."""

import contextlib
import functools
import importlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote
from zipfile import ZipFile

import anyio
import pytest
from pydantic import JsonValue
from pydantic_core import to_jsonable_python
from test_helpers.buffer import simulate_crashed_buffer_db
from test_helpers.utils import skip_if_trio

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.constants import LOG_SCHEMA_VERSION
from inspect_ai._util.file import filesystem
from inspect_ai._util.json import JsonChange
from inspect_ai.dataset._dataset import Sample
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._sample_limit import SampleLimitEvent
from inspect_ai.event._store import StoreEvent
from inspect_ai.log._condense import ATTACHMENT_PROTOCOL, CONTENT_PROTOCOL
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
from inspect_ai.log._recorders.buffer import filestore as filestore_module
from inspect_ai.log._recorders.buffer import types as buffer_types_module
from inspect_ai.log._recorders.buffer.database import (
    SampleBufferDatabase,
    sync_to_filestore,
)
from inspect_ai.log._recorders.buffer.filestore import (
    Manifest,
    SampleBufferFilestore,
    SampleManifest,
    Segment,
    cleanup_sample_buffer_filestore,
    cleanup_sample_buffer_filestores,
    segment_file_name,
    segment_name,
)
from inspect_ai.log._recorders.buffer.types import (
    AttachmentData,
    EventData,
    SampleData,
)
from inspect_ai.log._recorders.eval import LogStart
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.log._recover import (
    RecoveryNotAvailable,
    recover_eval_log_async,
    recoverable_eval_logs,
)
from inspect_ai.log._recover._buffer import (
    BufferRecoveryData,
    read_buffer_recovery_data,
)
from inspect_ai.model._chat_message import (
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.scorer._metric import Score
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec


def _make_model_event_dict(content: str) -> dict:
    """Create a ModelEvent and return its JSON-serializable dict."""
    event = ModelEvent(
        model="mockllm/model",
        input=[ChatMessageUser(content="test input")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput.from_content(model="mockllm/model", content=content),
    )
    return to_jsonable_python(event, exclude_none=True)


def _make_summary(
    id: str | int = "sample1",
    epoch: int = 1,
    completed: bool = False,
    limit: str | None = None,
) -> EvalSampleSummary:
    return EvalSampleSummary(
        id=id,
        epoch=epoch,
        input=f"input {id}",
        target=f"target {id}",
        started_at=datetime.now(timezone.utc).isoformat(),
        completed_at=datetime.now(timezone.utc).isoformat() if completed else None,
        limit=limit,
    )


def _write_segment_zip(
    dir_path: str,
    segment_id: int,
    sample_id: str | int,
    epoch: int,
    events: list[dict],
    attachments: list | None = None,
) -> None:
    """Write a segment ZIP file with the given events."""
    sample_data = SampleData(
        events=[
            EventData(
                id=i + 1,
                event_id=f"evt-{segment_id}-{i}",
                sample_id=str(sample_id),
                epoch=epoch,
                event=e,
            )
            for i, e in enumerate(events)
        ],
        attachments=attachments or [],
    )
    zip_path = os.path.join(dir_path, segment_name(segment_id))
    with ZipFile(zip_path, "w") as zf:
        zf.writestr(
            segment_file_name(sample_id, epoch),
            json.dumps(to_jsonable_python(sample_data, exclude_none=True)),
        )


def _create_filestore_fixture(
    temp_dir: str,
    num_segments: int = 3,
    sample_id: str = "sample1",
    epoch: int = 1,
    completed: bool = False,
) -> tuple[str, Manifest]:
    """Create a .eval file path and .buffer directory with manifest + segments.

    Returns (eval_path, manifest).
    """
    eval_path = os.path.join(temp_dir, "test.eval")

    # Create .buffer directory structure
    buffer_dir = os.path.join(temp_dir, ".buffer", "test")
    os.makedirs(buffer_dir, exist_ok=True)

    # Write segments
    segments = []
    for i in range(1, num_segments + 1):
        event_dict = _make_model_event_dict(f"response from segment {i}")
        _write_segment_zip(buffer_dir, i, sample_id, epoch, [event_dict])
        segments.append(Segment(id=i, last_event_id=i, last_attachment_id=0))

    # Write manifest
    summary = _make_summary(id=sample_id, epoch=epoch, completed=completed)
    manifest = Manifest(
        samples=[SampleManifest(summary=summary, segments=[s["id"] for s in segments])],
        segments=segments,
    )
    manifest_path = os.path.join(buffer_dir, "manifest.json")
    with open(manifest_path, "w") as f:
        f.write(manifest.model_dump_json())

    # Write .keep file (created by filestore constructor)
    with open(os.path.join(buffer_dir, ".keep"), "w") as f:
        pass

    return eval_path, manifest


def test_filestore_tags_s3_buffer_objects() -> None:
    """S3 buffer objects get the inspect-ephemeral tag and other filesystems get none."""
    s3 = SampleBufferFilestore("s3://bucket/logs/log.eval", create=False)
    assert s3._write_fs_options == {
        "s3_additional_kwargs": {"Tagging": "inspect-ephemeral=true"}
    }

    with tempfile.TemporaryDirectory() as temp_dir:
        local = SampleBufferFilestore(os.path.join(temp_dir, "log.eval"), create=False)
        assert local._write_fs_options == {}


def test_filestore_falls_back_when_tagging_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tagging-permission denial disables tagging and retries the write untagged."""
    fs = SampleBufferFilestore("s3://bucket/logs/log.eval", create=False)
    assert fs._write_fs_options  # tagging enabled to start

    calls: list[dict[str, object]] = []

    class _FakeFile:
        def write(self, data: object) -> None:
            pass

        def __enter__(self) -> "_FakeFile":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    def fake_open_file(
        file: str,
        mode: str,
        encoding: str = "utf-8",
        fs_options: dict[str, object] = {},
    ) -> "_FakeFile":
        calls.append({"file": file, "fs_options": fs_options})
        if fs_options:
            raise PermissionError(
                "An error occurred (AccessDenied) ... not authorized to "
                "perform: s3:PutObjectTagging"
            )
        return _FakeFile()

    monkeypatch.setattr(
        "inspect_ai.log._recorders.buffer.filestore.open_file", fake_open_file
    )

    fs._write_bytes("s3://bucket/logs/buf/segment.0.zip", b"data")

    # first attempt tagged (failed), second attempt untagged (succeeded)
    assert [c["fs_options"] for c in calls] == [
        {"s3_additional_kwargs": {"Tagging": "inspect-ephemeral=true"}},
        {},
    ]
    # tagging disabled for the rest of the session
    assert fs._write_fs_options == {}

    # subsequent writes go straight to untagged with no retry
    calls.clear()
    fs._write_bytes("s3://bucket/logs/buf/segment.1.zip", b"more")
    assert [c["fs_options"] for c in calls] == [{}]


def test_iter_sample_segments_reads_all() -> None:
    """iter_sample_segments yields all segments for a sample."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, manifest = _create_filestore_fixture(temp_dir, num_segments=3)

        filestore = SampleBufferFilestore(eval_path, create=False)
        results = list(filestore.iter_sample_segments("sample1", 1, manifest))

        assert len(results) == 3
        for seg_id, data in results:
            assert isinstance(data, SampleData)
            assert len(data.events) == 1


def test_iter_sample_segments_yields_in_id_order() -> None:
    """iter_sample_segments yields segments sorted by id regardless of manifest order.

    Pool dedup and MessageAccumulator depend on chronological order; the
    manifest's segment list is not guaranteed to be sorted.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, manifest = _create_filestore_fixture(temp_dir, num_segments=4)

        # Scramble manifest segment order
        scrambled = Manifest(
            samples=manifest.samples,
            segments=[manifest.segments[i] for i in [2, 0, 3, 1]],
        )

        filestore = SampleBufferFilestore(eval_path, create=False)
        results = list(filestore.iter_sample_segments("sample1", 1, scrambled))
        seg_ids = [seg_id for seg_id, _ in results]
        assert seg_ids == sorted(seg_ids)


def test_iter_sample_segments_skips_missing() -> None:
    """iter_sample_segments skips missing segments with a warning."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, manifest = _create_filestore_fixture(temp_dir, num_segments=3)

        # Delete segment 2
        buffer_dir = os.path.join(temp_dir, ".buffer", "test")
        os.remove(os.path.join(buffer_dir, segment_name(2)))

        filestore = SampleBufferFilestore(eval_path, create=False)
        results = list(filestore.iter_sample_segments("sample1", 1, manifest))

        # Should get 2 segments (1 and 3), skipping missing segment 2
        assert len(results) == 2
        seg_ids = [seg_id for seg_id, _ in results]
        assert 1 in seg_ids
        assert 3 in seg_ids
        assert 2 not in seg_ids


def test_iter_sample_segments_skips_corrupt() -> None:
    """iter_sample_segments skips corrupt segments with a warning."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, manifest = _create_filestore_fixture(temp_dir, num_segments=3)

        # Corrupt segment 2
        buffer_dir = os.path.join(temp_dir, ".buffer", "test")
        with open(os.path.join(buffer_dir, segment_name(2)), "wb") as f:
            f.write(b"not a zip file")

        filestore = SampleBufferFilestore(eval_path, create=False)
        results = list(filestore.iter_sample_segments("sample1", 1, manifest))

        assert len(results) == 2
        seg_ids = [seg_id for seg_id, _ in results]
        assert 2 not in seg_ids


def test_filestore_fallback_when_no_db() -> None:
    """read_buffer_recovery_data falls back to filestore when no SQLite DB exists."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, _ = _create_filestore_fixture(
            temp_dir, num_segments=2, completed=True
        )
        db_dir = os.path.join(temp_dir, "empty_db_dir")

        recovery = read_buffer_recovery_data(eval_path, db_dir=db_dir)

        assert recovery is not None
        assert isinstance(recovery, BufferRecoveryData)
        assert len(recovery.completed) == 1
        assert len(recovery.in_progress) == 0
        assert recovery.buffer is not None


def test_filestore_fallback_in_progress_sample() -> None:
    """Filestore fallback correctly classifies in-progress samples."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, _ = _create_filestore_fixture(
            temp_dir, num_segments=2, completed=False
        )
        db_dir = os.path.join(temp_dir, "empty_db_dir")

        recovery = read_buffer_recovery_data(eval_path, db_dir=db_dir)

        assert recovery is not None
        assert len(recovery.completed) == 0
        assert len(recovery.in_progress) == 1


def test_filestore_fallback_no_manifest() -> None:
    """Returns None when neither DB nor filestore manifest exists."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")
        db_dir = os.path.join(temp_dir, "empty_db_dir")

        recovery = read_buffer_recovery_data(eval_path, db_dir=db_dir)
        assert recovery is None


def _write_crashed_eval(
    path: str,
    task: str = "test_task",
    sandbox: SandboxEnvironmentSpec | None = None,
    sample_ids: list[str] | None = None,
) -> None:
    """Write a minimal crashed .eval file (no header.json)."""
    eval_spec = EvalSpec(
        created=datetime.now(timezone.utc).isoformat(),
        task=task,
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=1, sample_ids=sample_ids),
        config=EvalConfig(),
        sandbox=sandbox,
    )
    plan = EvalPlan()
    log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)
    with ZipFile(path, "w") as zf:
        zf.writestr(
            "_journal/start.json",
            json.dumps(to_jsonable_python(log_start, exclude_none=True)),
        )


async def test_recover_from_filestore_end_to_end() -> None:
    """Full recovery using filestore segments when no SQLite DB exists."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=3, completed=False
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.status == "error"
            assert log.samples is not None
            assert len(log.samples) == 1

            # Verify the recovered sample has messages
            sample = log.samples[0]
            assert sample.id == "sample1"

            # Verify it can be read back
            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            assert len(read_log.samples) == 1


async def test_recover_from_filestore_prefers_buffer_over_seeded_record() -> None:
    """Shared-filestore recovery also lets a buffer entry supersede a seeded record.

    The crashed log is a seeded retry attempt: "sample1"'s record is the prior
    attempt's failure, completed minutes before this attempt began. The
    filestore holds this attempt's completed re-run of it, started later.
    """
    from inspect_ai._util.error import EvalError
    from inspect_ai.log._log import EvalSample

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=2, sample_id="sample1", completed=True
            )
            eval_spec = EvalSpec(
                created=datetime.now(timezone.utc).isoformat(),
                task="test_task",
                model="mockllm/model",
                dataset=EvalDataset(name="test", samples=1, sample_ids=["sample1"]),
                config=EvalConfig(),
            )
            log_start = LogStart(
                version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=EvalPlan()
            )
            seeded = EvalSample(
                id="sample1",
                epoch=1,
                input="input sample1",
                target="target sample1",
                error=EvalError(
                    message="prior failure", traceback="", traceback_ansi=""
                ),
                started_at=(
                    datetime.now(timezone.utc) - timedelta(minutes=6)
                ).isoformat(),
                completed_at=(
                    datetime.now(timezone.utc) - timedelta(minutes=5)
                ).isoformat(),
            )
            with ZipFile(eval_path, "w") as zf:
                zf.writestr(
                    "_journal/start.json",
                    json.dumps(to_jsonable_python(log_start, exclude_none=True)),
                )
                zf.writestr(
                    "samples/sample1_epoch_1.json",
                    json.dumps(to_jsonable_python(seeded, exclude_none=True)),
                )
                zf.writestr(
                    "_journal/summaries/1.json",
                    json.dumps(
                        [to_jsonable_python(seeded.summary(), exclude_none=True)]
                    ),
                )
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.samples is not None and len(log.samples) == 1
            (sample,) = log.samples
            assert sample.id == "sample1"
            # the filestore's re-run, not the inherited failure
            assert sample.error is None
            assert any(getattr(e, "event", "") == "model" for e in sample.events)


async def test_recover_from_filestore_incomplete_action_error_finalizes() -> None:
    """Streaming (filestore) recovery honors incomplete_action='error'.

    The single expected sample (recorded by its string id) is in progress;
    resolving it as an error leaves every expected sample final, so the
    recovered log finalizes with status 'success'.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=3, completed=False
            )
            _write_crashed_eval(eval_path, sample_ids=["sample1"])
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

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
            assert log.results.total_samples == 1

            read_log = await read_eval_log_async(output_path)
            assert read_log.status == "success"
            assert read_log.samples is not None
            resolved = read_log.samples[0]
            assert resolved.error is not None
            assert "terminated by operator during recovery" in resolved.error.message


async def test_recover_from_filestore_with_missing_segment() -> None:
    """Recovery continues with best-effort when a segment is missing."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=3, completed=False
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            # Delete segment 2
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.remove(os.path.join(buffer_dir, segment_name(2)))

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            # Recovery should succeed with remaining segments
            assert log.status == "error"
            assert log.samples is not None
            assert len(log.samples) == 1


def test_db_takes_priority_over_filestore() -> None:
    """When both SQLite DB and filestore exist, SQLite is used."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, _ = _create_filestore_fixture(
            temp_dir, num_segments=2, completed=True
        )
        db_dir = os.path.join(temp_dir, "bufferdb")

        # Also create a buffer DB (from test_recover_buffer.py pattern)
        from pathlib import Path

        from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
        from inspect_ai.log._recorders.types import SampleEvent

        buffer = SampleBufferDatabase(eval_path, create=True, db_dir=Path(db_dir))
        started = EvalSampleSummary(
            id=99,
            epoch=1,
            input="db input",
            target="db target",
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        buffer.start_sample(started)
        event = ModelEvent(
            model="mockllm/model",
            input=[ChatMessageUser(content="test")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
            output=ModelOutput.from_content(model="mockllm/model", content="db output"),
        )
        buffer.log_events([SampleEvent(id=99, epoch=1, event=event)])
        # simulate a crashed process: snapshot the DB (incl. hot WAL) under a dead PID
        simulate_crashed_buffer_db(buffer)

        recovery = read_buffer_recovery_data(eval_path, db_dir=db_dir)

        assert recovery is not None
        # Should have only the DB sample (id=99), not the filestore sample (id=sample1)
        all_samples = recovery.completed + recovery.in_progress
        sample_ids = [s.id for s in all_samples]
        assert sample_ids == [99]


async def test_recover_no_events_flag() -> None:
    """Recovery with no_events=True produces samples without event transcript."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=2, completed=False
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            log = await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=db_dir,
                no_events=True,
            )

            assert log.samples is not None
            assert len(log.samples) == 1
            sample = log.samples[0]
            # Messages should be present
            assert len(sample.messages) > 0
            # Events should be empty
            assert sample.events == []


def test_recoverable_eval_logs_with_filestore() -> None:
    """recoverable_eval_logs discovers filestore-backed crashed logs."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path, _ = _create_filestore_fixture(
            temp_dir, num_segments=2, completed=False
        )
        _write_crashed_eval(eval_path)
        db_dir = os.path.join(temp_dir, "empty_db_dir")

        result = recoverable_eval_logs(log_dir=temp_dir, _db_dir=db_dir)

        assert len(result) == 1
        assert result[0].source == "filestore"
        assert result[0].in_progress_samples == 1


async def test_recover_filestore_cleanup() -> None:
    """Verify .buffer/ directory is removed after recovery by default."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=2, completed=False
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            assert os.path.exists(buffer_dir)

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=True, _db_dir=db_dir
            )

            assert not os.path.exists(buffer_dir)


async def test_recover_filestore_no_cleanup() -> None:
    """Verify .buffer/ directory preserved with cleanup=False."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=2, completed=False
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            buffer_dir = os.path.join(temp_dir, ".buffer", "test")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert os.path.exists(buffer_dir)


async def _cleanup_filestores_scenario() -> None:
    """Run post-eval buffer cleanup against a finished and a running eval."""

    async def write_log(path: str, status: Literal["started", "success"]) -> None:
        log = EvalLog(
            eval=EvalSpec(
                created=datetime.now(timezone.utc).isoformat(),
                task="test_task",
                model="mockllm/model",
                dataset=EvalDataset(name="test", samples=1),
                config=EvalConfig(),
            ),
            status=status,
        )
        await write_eval_log_async(log, path)

    # Backslashes are ordinary filename characters on POSIX.
    running_name = r"team\trial" if os.name == "posix" else "running"
    directory_suffix = "\\" if os.name == "posix" else ""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory(suffix=directory_suffix) as temp_dir:
            await write_log(os.path.join(temp_dir, "finished.eval"), "success")
            SampleBufferFilestore(
                os.path.join(temp_dir, "finished.eval")
            ).write_manifest(Manifest())
            running_log = os.path.join(temp_dir, f"{running_name}.eval")
            await write_log(running_log, "started")
            SampleBufferFilestore(running_log).write_manifest(Manifest())

            await cleanup_sample_buffer_filestores(temp_dir)

            # finished eval's buffer removed, running eval's buffer kept
            assert not os.path.exists(os.path.join(temp_dir, ".buffer", "finished"))
            assert (
                Path(temp_dir) / ".buffer" / running_name / "manifest.json"
            ).is_file()
            assert SampleBufferFilestore.running_tasks(temp_dir) == [
                f"{running_name}.eval"
            ]


async def test_cleanup_sample_buffer_filestores() -> None:
    """Post-eval cleanup removes finished buffers and keeps running ones."""
    await _cleanup_filestores_scenario()


def test_cleanup_sample_buffer_filestores_trio() -> None:
    """The cleanup header reads work under the trio backend.

    Uses anyio.run(backend="trio") directly so the trio path runs on regular
    CI (see the NOTE above the trio tests in test_eval_log.py).
    """
    anyio.run(_cleanup_filestores_scenario, backend="trio")


@contextlib.contextmanager
def _separate_moto_server() -> Iterator[str]:
    """A moto server in its own process, so it shares no state with `mock_s3`."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "moto.server", "-p", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        endpoint = f"http://127.0.0.1:{port}"
        for _ in range(100):
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                break
            time.sleep(0.1)
        yield endpoint
    finally:
        server.terminate()
        server.wait()


# s3a:// reads the log from fsspec's configured store, which owns the buffer
@skip_if_trio
async def test_cleanup_keeps_an_s3a_buffer_when_another_endpoint_lacks_the_log(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import boto3

    S3FileSystem = importlib.import_module("s3fs").S3FileSystem
    with _separate_moto_server() as endpoint:
        conf = importlib.import_module("fsspec.config").conf
        monkeypatch.setitem(conf, "s3", {"endpoint_url": endpoint})
        S3FileSystem.clear_instance_cache()
        s3 = boto3.client("s3", endpoint_url=endpoint)
        s3.create_bucket(
            Bucket="test-bucket",
            CreateBucketConfiguration={"LocationConstraint": "us-west-1"},
        )
        log = EvalLog(
            eval=EvalSpec(
                created=datetime.now(timezone.utc).isoformat(),
                task="test_task",
                model="mockllm/model",
                dataset=EvalDataset(name="test", samples=1),
                config=EvalConfig(),
            ),
            status="started",
        )
        await write_eval_log_async(log, str(tmp_path / "run.eval"))
        body = (tmp_path / "run.eval").read_bytes()
        s3.put_object(Bucket="test-bucket", Key="logs/run.eval", Body=body)
        buffer = ["logs/.buffer/run/.keep", "logs/.buffer/run/manifest.json"]
        for key in buffer:
            s3.put_object(Bucket="test-bucket", Key=key, Body=b"{}")

        try:
            async with AsyncFilesystem():
                await cleanup_sample_buffer_filestores("s3a://test-bucket/logs")
        finally:
            S3FileSystem.clear_instance_cache()

        listed = s3.list_objects_v2(Bucket="test-bucket", Prefix="logs/.buffer/")
        assert sorted(o["Key"] for o in listed.get("Contents", [])) == buffer


def _create_multi_sample_fixture(temp_dir: str) -> tuple[str, Manifest]:
    """Create a filestore fixture with multiple samples."""
    eval_path = os.path.join(temp_dir, "test.eval")
    buffer_dir = os.path.join(temp_dir, ".buffer", "test")
    os.makedirs(buffer_dir, exist_ok=True)

    # Sample 1: completed, 2 segments
    # Sample 2: in-progress, 1 segment
    segments = []

    # Segment 1: sample1 data
    event1 = _make_model_event_dict("answer for sample1 seg1")
    _write_segment_zip(buffer_dir, 1, "s1", 1, [event1])
    segments.append(Segment(id=1, last_event_id=1, last_attachment_id=0))

    # Segment 2: sample1 data
    event2 = _make_model_event_dict("answer for sample1 seg2")
    _write_segment_zip(buffer_dir, 2, "s1", 1, [event2])
    segments.append(Segment(id=2, last_event_id=2, last_attachment_id=0))

    # Segment 3: sample2 data
    event3 = _make_model_event_dict("partial answer for sample2")
    _write_segment_zip(buffer_dir, 3, "s2", 1, [event3])
    segments.append(Segment(id=3, last_event_id=1, last_attachment_id=0))

    summary1 = _make_summary(id="s1", epoch=1, completed=True)
    summary2 = _make_summary(id="s2", epoch=1, completed=False)

    manifest = Manifest(
        samples=[
            SampleManifest(summary=summary1, segments=[1, 2]),
            SampleManifest(summary=summary2, segments=[3]),
        ],
        segments=segments,
    )

    with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
        f.write(manifest.model_dump_json())
    with open(os.path.join(buffer_dir, ".keep"), "w") as f:
        pass

    return eval_path, manifest


async def test_recover_multi_sample() -> None:
    """Recovery with multiple samples, some completed and some in-progress."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_multi_sample_fixture(temp_dir)

            eval_spec = EvalSpec(
                created=datetime.now(timezone.utc).isoformat(),
                task="test_task",
                model="mockllm/model",
                dataset=EvalDataset(name="test", samples=2),
                config=EvalConfig(),
            )
            plan = EvalPlan()
            log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)
            with ZipFile(eval_path, "w") as zf:
                zf.writestr(
                    "_journal/start.json",
                    json.dumps(to_jsonable_python(log_start, exclude_none=True)),
                )

            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            log = await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            assert log.samples is not None
            assert len(log.samples) == 2

            sample_ids = {s.id for s in log.samples}
            assert "s1" in sample_ids
            assert "s2" in sample_ids

            # s2 should have a cancellation error (in-progress)
            s2 = next(s for s in log.samples if s.id == "s2")
            assert s2.error is not None
            assert "CancelledError" in s2.error.message

            # s1 should not have a cancellation error (completed)
            s1 = next(s for s in log.samples if s.id == "s1")
            assert s1.error is None


def test_filestore_fallback_empty_manifest() -> None:
    """Filestore with empty manifest (no samples) returns empty recovery data."""
    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")
        buffer_dir = os.path.join(temp_dir, ".buffer", "test")
        os.makedirs(buffer_dir, exist_ok=True)

        manifest = Manifest(samples=[], segments=[])
        with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
            f.write(manifest.model_dump_json())
        with open(os.path.join(buffer_dir, ".keep"), "w") as f:
            pass

        db_dir = os.path.join(temp_dir, "empty_db_dir")
        recovery = read_buffer_recovery_data(eval_path, db_dir=db_dir)

        assert recovery is not None
        assert len(recovery.completed) == 0
        assert len(recovery.in_progress) == 0


async def test_streaming_recovery_has_events_data() -> None:
    """Streaming recovery produces condensed events with events_data pools.

    The on-disk sample JSON contains events_data with message/call pools
    and condensed events with input_refs. On read, resolve_sample_events_data
    expands the refs and sets events_data to None, so we verify that
    the resolved events have full input lists.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            # Create fixture with multiple segments so pool dedup has work to do.
            # Each segment has a ModelEvent with the same user input message,
            # so the message pool should contain that message once.
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=3, completed=True
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            # Read the raw sample JSON from the ZIP to verify events_data is present
            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                assert len(sample_names) == 1
                raw = json.loads(zf.read(sample_names[0]))

            assert "events_data" in raw
            assert raw["events_data"] is not None
            assert len(raw["events_data"]["messages"]) > 0

            # Verify condensed events have input_refs in the raw JSON
            model_events_raw = [e for e in raw["events"] if e.get("event") == "model"]
            assert len(model_events_raw) == 3
            for me in model_events_raw:
                assert "input_refs" in me
                assert me["input"] == []

            # Verify summaries.json is populated (streaming path must track summaries)
            with ZipFile(output_path, "r") as zf:
                summaries_raw = json.loads(zf.read("summaries.json"))
                assert len(summaries_raw) == 1

            # Verify the file can be read back and events expand correctly
            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            read_sample = read_log.samples[0]
            read_model_events = [
                e for e in read_sample.events if isinstance(e, ModelEvent)
            ]
            # After read, events_data is resolved (inputs restored)
            for me in read_model_events:
                assert len(me.input) > 0
                assert me.input_refs is None


async def test_streaming_recovery_preserves_synced_message_pool() -> None:
    """Recovery keeps pools from segments produced by sync_to_filestore."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = Path(temp_dir) / "db"
            db_dir.mkdir()

            db = SampleBufferDatabase(location=eval_path, create=True, db_dir=db_dir)
            filestore = SampleBufferFilestore(eval_path, create=True)

            db.start_sample(_make_summary(id="sample1", epoch=1, completed=False))
            db.log_events(
                [
                    SampleEvent(
                        id="sample1",
                        epoch=1,
                        event=ModelEvent(
                            model="mockllm/model",
                            input=[ChatMessageUser(content="pooled user message")],
                            tools=[],
                            tool_choice="auto",
                            config=GenerateConfig(),
                            output=ModelOutput.from_content(
                                model="mockllm/model", content="pooled response"
                            ),
                        ),
                    )
                ]
            )
            db.complete_sample(
                _make_summary(id="sample1", epoch=1, completed=True),
                sample_metadata=None,
            )
            sync_to_filestore(db, filestore)

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))

            assert raw["events_data"] is not None
            assert raw["events_data"]["messages"][0]["content"] == (
                "pooled user message"
            )
            [model_event] = [e for e in raw["events"] if e.get("event") == "model"]
            assert model_event["input"] == []
            assert model_event["input_refs"] == [[0, 1]]

            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            [read_sample] = read_log.samples
            [read_model_event] = [
                e for e in read_sample.events if isinstance(e, ModelEvent)
            ]
            assert read_model_event.input[0].content == "pooled user message"
            assert read_sample.messages[0].content == "pooled user message"


async def test_streaming_recovery_preserves_full_sample_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared filestore recovery uses full metadata, not its summary copy."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = Path(temp_dir) / "db"
            db_dir.mkdir()
            db = SampleBufferDatabase(location=eval_path, create=True, db_dir=db_dir)
            filestore = SampleBufferFilestore(eval_path, create=True)
            initial = {"world": {f"cell-{i}": {"active": True} for i in range(80)}}
            final = {
                "world": {
                    **initial["world"],
                    "solver-added": {"active": False},
                }
            }
            started = EvalSampleSummary(
                id="sample1",
                epoch=1,
                input="input sample1",
                target="target sample1",
                metadata=initial,
                scores={"accuracy": Score(value=1)},
            )
            completed = started.model_copy(
                update={"completed_at": datetime.now(timezone.utc).isoformat()}
            )

            db.start_sample(started)
            db.complete_sample(completed, sample_metadata=final)
            sync_to_filestore(db, filestore)

            manifest = filestore.read_manifest()
            assert manifest is not None
            assert manifest.samples[0].summary.metadata["world"] == (
                "Key removed from summary (> 1k)"
            )
            assert filestore.read_sample_metadata("sample1", 1, manifest) == final

            from inspect_ai._eval.task import results as results_module

            metric_sample_metadata: list[dict[str, Any] | None] = []
            original_eval_results = results_module.eval_results

            def capture_eval_results(*args: Any, **kwargs: Any):
                scores = kwargs["scores"]
                if scores:
                    metric_sample_metadata.append(scores[0]["accuracy"].sample_metadata)
                return original_eval_results(*args, **kwargs)

            monkeypatch.setattr(results_module, "eval_results", capture_eval_results)

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].metadata == final
            assert metric_sample_metadata == [final]


async def test_streaming_recovery_defaults_missing_init_metadata() -> None:
    """An in-progress metadata-less sample remains readable after recovery."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = Path(temp_dir) / "db"
            db_dir.mkdir()
            db = SampleBufferDatabase(location=eval_path, create=True, db_dir=db_dir)
            filestore = SampleBufferFilestore(eval_path, create=True)
            sample = Sample(
                id="sample1",
                input="input sample1",
                target="target sample1",
                metadata=None,
            )
            started = EvalSampleSummary(
                id="sample1",
                epoch=1,
                input=sample.input,
                target=sample.target,
            )

            db.start_sample(started)
            db.log_events(
                [
                    SampleEvent(
                        id="sample1",
                        epoch=1,
                        event=SampleInitEvent(sample=sample, state={}),
                    )
                ]
            )
            sync_to_filestore(db, filestore)

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].metadata == {}


@pytest.mark.parametrize("sidecar_failure", ["missing", "hash_mismatch"])
async def test_streaming_recovery_falls_back_on_unavailable_metadata_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    sidecar_failure: str,
) -> None:
    warnings: list[str] = []

    def capture_warning(msg: object, *args: object, **_kwargs: object) -> None:
        warnings.append(str(msg) % args if args else str(msg))

    monkeypatch.setattr(filestore_module.logger, "warning", capture_warning)
    monkeypatch.setattr(buffer_types_module.logger, "warning", capture_warning)
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = Path(temp_dir) / "db"
            db_dir.mkdir()
            db = SampleBufferDatabase(location=eval_path, create=True, db_dir=db_dir)
            filestore = SampleBufferFilestore(eval_path, create=True)
            initial = {"world": {f"cell-{i}": {"active": True} for i in range(80)}}
            final = {
                "world": {
                    **initial["world"],
                    "solver-added": {"active": False},
                }
            }
            sample = Sample(
                id="sample1",
                input="input sample1",
                target="target sample1",
                metadata=initial,
            )
            started = EvalSampleSummary(
                id="sample1",
                epoch=1,
                input=sample.input,
                target=sample.target,
                metadata=initial,
            )
            completed = started.model_copy(
                update={"completed_at": datetime.now(timezone.utc).isoformat()}
            )

            db.start_sample(started)
            db.log_events(
                [
                    SampleEvent(
                        id="sample1",
                        epoch=1,
                        event=SampleInitEvent(sample=sample, state={}),
                    )
                ]
            )
            db.complete_sample(completed, sample_metadata=final)
            sync_to_filestore(db, filestore)

            manifest = filestore.read_manifest()
            assert manifest is not None
            metadata_hash = manifest.samples[0].metadata_hash
            assert metadata_hash is not None
            metadata_path = Path(
                filestore._sample_sidecar_file("metadata", "sample1", 1, metadata_hash)
            )
            if sidecar_failure == "missing":
                metadata_path.unlink()
            else:
                metadata_path.write_bytes(b"{}")

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            assert recovered.samples[0].metadata == initial
            assert any(
                "Unable to read sample metadata for id=sample1 epoch=1" in warning
                for warning in warnings
            )


@pytest.mark.parametrize("sidecar", ["ok", "empty", "missing", "hash_mismatch"])
async def test_streaming_recovery_store_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    sidecar: str,
) -> None:
    warnings: list[str] = []

    def capture_warning(msg: object, *args: object, **_kwargs: object) -> None:
        warnings.append(str(msg) % args if args else str(msg))

    monkeypatch.setattr(filestore_module.logger, "warning", capture_warning)
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            db_dir = Path(temp_dir) / "db"
            db_dir.mkdir()
            db = SampleBufferDatabase(location=eval_path, create=True, db_dir=db_dir)
            filestore = SampleBufferFilestore(eval_path, create=True)
            sample = Sample(id="sample1", input="input", target="target")
            started = EvalSampleSummary(
                id="sample1", epoch=1, input=sample.input, target=sample.target
            )
            completed = started.model_copy(
                update={"completed_at": datetime.now(timezone.utc).isoformat()}
            )
            final_store: dict[str, Any] = {} if sidecar == "empty" else {"final": 1}

            db.start_sample(started)
            db.log_events(
                [
                    SampleEvent(
                        id="sample1",
                        epoch=1,
                        event=SampleInitEvent(sample=sample, state={}),
                    ),
                    SampleEvent(
                        id="sample1",
                        epoch=1,
                        event=StoreEvent(
                            changes=[JsonChange(op="add", path="/replayed", value=1)]
                        ),
                    ),
                ]
            )
            db.complete_sample(
                completed, sample_metadata=None, sample_store=final_store
            )
            sync_to_filestore(db, filestore)

            store_files = list(Path(filestore._dir).glob("store.*.json"))
            assert len(store_files) == (0 if sidecar == "empty" else 1)
            if sidecar == "missing":
                store_files[0].unlink()
            elif sidecar == "hash_mismatch":
                store_files[0].write_bytes(b"{}")

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            recovered = await read_eval_log_async(output_path)
            assert recovered.samples is not None
            store_warned = any(
                "Unable to read sample store for id=sample1 epoch=1" in warning
                for warning in warnings
            )
            if sidecar in ("ok", "empty"):
                assert recovered.samples[0].store == final_store
                assert not store_warned
            else:
                # the replayed StoreEvents are the fallback
                assert recovered.samples[0].store == {"replayed": 1}
                assert store_warned


async def test_streaming_recovery_sample_with_no_events() -> None:
    """Samples with segments but no events still appear in the ZIP and summaries.

    Streaming recovery must not silently drop samples whose segments yielded
    no events - the sample is real (it has a summary) and skipping it would
    desync the ZIP entries from summaries.json.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            # One segment with zero events
            _write_segment_zip(buffer_dir, 1, "sample1", 1, events=[])
            segments = [Segment(id=1, last_event_id=0, last_attachment_id=0)]
            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=segments,
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                assert len(sample_names) == 1
                raw = json.loads(zf.read(sample_names[0]))
                summaries_raw = json.loads(zf.read("summaries.json"))

            # Sample entry and summary entry are both present and consistent
            assert raw["id"] == "sample1"
            assert raw["events"] == []
            assert raw["messages"] == []
            assert len(summaries_raw) == 1
            assert summaries_raw[0]["id"] == "sample1"

            # Schema-complete keyset: every EvalSample field must be emitted
            expected_keys = set(EvalSample.model_fields.keys())
            assert expected_keys.issubset(raw.keys())
            assert set(raw.keys()) <= expected_keys


async def test_streaming_recovery_handles_many_attachments() -> None:
    """Streaming recovery accumulates attachments on disk, not in RAM.

    Creates a sample with 50 segments, each producing a unique attachment
    of ~100 KB (content large enough that condense_event promotes it to
    an attachment). Verifies all attachments make it into the recovered
    ZIP and round-trip through read_eval_log.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            segments = []
            num_segments = 50
            attachment_chunk = "x" * 100_000  # 100KB, above condense threshold
            for i in range(1, num_segments + 1):
                unique_content = f"{attachment_chunk}-seg-{i}"
                event = ModelEvent(
                    model="mockllm/model",
                    input=[ChatMessageUser(content=unique_content)],
                    tools=[],
                    tool_choice="auto",
                    config=GenerateConfig(),
                    output=ModelOutput.from_content(
                        model="mockllm/model", content=f"reply {i}"
                    ),
                )
                event_dict = to_jsonable_python(event, exclude_none=True)
                _write_segment_zip(buffer_dir, i, "sample1", 1, [event_dict])
                segments.append(Segment(id=i, last_event_id=i, last_attachment_id=0))

            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[
                    SampleManifest(
                        summary=summary, segments=[s["id"] for s in segments]
                    )
                ],
                segments=segments,
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                assert len(sample_names) == 1
                raw = json.loads(zf.read(sample_names[0]))

            assert len(raw["attachments"]) == num_segments
            values = set(raw["attachments"].values())
            for i in range(1, num_segments + 1):
                assert f"{attachment_chunk}-seg-{i}" in values

            read_log = await read_eval_log_async(
                output_path, resolve_attachments="full"
            )
            assert read_log.samples is not None
            read_sample = read_log.samples[0]
            first_model_event = next(
                e for e in read_sample.events if isinstance(e, ModelEvent)
            )
            assert len(first_model_event.input[0].text) >= 100_000


async def test_streaming_recovery_sample_id_with_unsafe_chars() -> None:
    """Sample ids with path-unsafe characters must not break recovery."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            unsafe_id = "../etc/passwd"  # contains / and ..
            event = ModelEvent(
                model="mockllm/model",
                input=[ChatMessageUser(content="hi")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput.from_content(model="mockllm/model", content="hello"),
            )
            event_dict = to_jsonable_python(event, exclude_none=True)
            _write_segment_zip(buffer_dir, 1, unsafe_id, 1, [event_dict])

            segment = Segment(id=1, last_event_id=1, last_attachment_id=0)
            summary = _make_summary(id=unsafe_id, epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=[segment],
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            # Recovery must succeed despite the unsafe id
            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            # The recovery having completed is itself the key assertion.
            # Verify the recovered log is readable and contains the unsafe id
            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            assert len(read_log.samples) == 1
            assert read_log.samples[0].id == unsafe_id  # id preserved in manifest

            # Guard against path traversal: nothing should be written outside
            # the .eval zip (e.g. no etc/passwd on disk next to it).
            assert not os.path.exists(os.path.join(temp_dir, "etc"))
            assert not os.path.exists(os.path.join(temp_dir, "etc", "passwd"))


@pytest.mark.parametrize(
    ("protocol", "hash_"),
    [
        (ATTACHMENT_PROTOCOL, "deadbeefcafe0000deadbeefcafe0000"),
        (ATTACHMENT_PROTOCOL, "album/café"),
        (CONTENT_PROTOCOL, "album/photo"),
    ],
)
async def test_streaming_recovery_merges_segment_attachment_pool(
    protocol: str, hash_: str
) -> None:
    """Segment attachment pool must be merged into recovered ZIP.

    The live buffer writer condenses events into `attachment://<hash>` refs
    and stores content in `SampleData.attachments`. Recovery must merge
    the pool back in -- if it doesn't, refs dangle and `read_eval_log`
    can't resolve them.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            # Large content (would be condensed at write time by the live writer)
            payload = "x" * 5_000

            # Buffer events can contain current or legacy attachment references.
            reference = f"{protocol}{hash_}"
            event = ModelEvent(
                model="mockllm/model",
                input=[ChatMessageUser(content=reference)],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput.from_content(model="mockllm/model", content="hello"),
            )
            event_dict = to_jsonable_python(event, exclude_none=True)

            # Write segment with BOTH the pre-condensed event AND the attachment pool
            _write_segment_zip(
                buffer_dir,
                1,
                "sample1",
                1,
                [event_dict],
                attachments=[
                    AttachmentData(
                        id=1,
                        sample_id="sample1",
                        epoch=1,
                        hash=hash_,
                        content=payload,
                    )
                ],
            )

            segment = Segment(id=1, last_event_id=1, last_attachment_id=1)
            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=[segment],
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            # The recovered ZIP must contain the attachment content keyed by hash
            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                assert len(sample_names) == 1
                raw = json.loads(zf.read(sample_names[0]))

            assert raw["attachments"].get(hash_) == payload, (
                f"Expected attachment {hash_} to be merged from segment pool, "
                f"got keys={list(raw['attachments'].keys())}"
            )
            expected_content = payload if protocol == ATTACHMENT_PROTOCOL else reference
            assert raw["messages"][0]["content"] == expected_content

            # End-to-end resolution must work
            read_log = await read_eval_log_async(
                output_path, resolve_attachments="full"
            )
            assert read_log.samples is not None
            read_sample = read_log.samples[0]
            first_model_event = next(
                e for e in read_sample.events if isinstance(e, ModelEvent)
            )
            # After resolve, the ref should have expanded to payload
            assert first_model_event.input[0].text == payload


def _write_sample_init_event_dict(
    sample: Sample,
) -> dict[str, JsonValue]:
    """Return a JSON-serializable dict for a SampleInitEvent."""
    event = SampleInitEvent(sample=sample, state=None)
    return to_jsonable_python(event, exclude_none=False)


def _write_sample_limit_event_dict(
    type: str, limit: float | None, message: str = "hit"
) -> dict[str, JsonValue]:
    """Return a JSON-serializable dict for a SampleLimitEvent."""
    event = SampleLimitEvent(type=type, limit=limit, message=message)  # type: ignore[arg-type]
    return to_jsonable_python(event, exclude_none=False)


async def test_streaming_recovery_emits_all_eval_sample_fields() -> None:
    """Streaming recovery emits every EvalSample field (keyset complete).

    A fixture with no SampleInitEvent/SampleLimitEvent; verify defaults
    match what a pydantic-serialized EvalSample would produce.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=2, completed=True
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                assert len(sample_names) == 1
                raw = json.loads(zf.read(sample_names[0]))

            expected_keys = set(EvalSample.model_fields.keys())
            missing = expected_keys - set(raw.keys())
            unexpected = set(raw.keys()) - expected_keys
            assert not missing, f"Missing keys: {missing}"
            assert not unexpected, f"Unexpected keys: {unexpected}"

            # Defaults for a fixture with no init/limit events
            assert raw["sandbox"] is None
            assert raw["files"] is None
            assert raw["setup"] is None
            assert raw["store"] == {}
            assert raw["timelines"] is None
            assert raw["invalidation"] is None
            assert raw["error_retries"] is None
            assert raw["limit"] is None

            # Read-back round-trip: keyset equals emitted keyset
            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            read_keys = set(read_log.samples[0].model_dump(mode="json").keys())
            assert read_keys == set(raw.keys())


@pytest.mark.parametrize("fixture_completed", [False, True])
async def test_streaming_recovery_marks_summary_completed(
    fixture_completed: bool,
) -> None:
    """Recovered summaries always carry ``completed=True``.

    Matches the invariant of ``EvalSample.summary()`` at ``_log.py:487``
    -- once a sample has been written, its summary is "completed" in the
    log-index sense, regardless of whether the original run finished.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=2, completed=fixture_completed
            )
            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                summaries = json.loads(zf.read("summaries.json"))

            assert len(summaries) == 1
            assert summaries[0]["completed"] is True


async def test_streaming_recovery_carries_sample_init_fields() -> None:
    """Per-sample sandbox/files/setup propagate from SampleInitEvent."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            init_event = _write_sample_init_event_dict(
                Sample(
                    input="hello",
                    target="hi",
                    sandbox=("docker", "compose.yaml"),
                    files={"a.txt": "contents"},
                    setup="echo hi",
                )
            )
            model_event = _make_model_event_dict("response")

            _write_segment_zip(buffer_dir, 1, "sample1", 1, [init_event, model_event])
            segments = [Segment(id=1, last_event_id=2, last_attachment_id=0)]
            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=segments,
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path, sandbox=SandboxEnvironmentSpec("local"))
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))

            assert raw["sandbox"] == {"type": "docker", "config": "compose.yaml"}
            assert raw["files"] == ["a.txt"]
            assert raw["setup"] == "echo hi"


async def test_streaming_recovery_inherits_eval_sandbox() -> None:
    """When no SampleInitEvent, sandbox falls back to eval-level spec."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path, _ = _create_filestore_fixture(
                temp_dir, num_segments=1, completed=True
            )
            _write_crashed_eval(
                eval_path, sandbox=SandboxEnvironmentSpec(type="docker")
            )
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))

            assert raw["sandbox"] is not None
            assert raw["sandbox"]["type"] == "docker"
            # No per-sample init → files/setup stay None
            assert raw["files"] is None
            assert raw["setup"] is None


async def test_streaming_recovery_captures_sample_limit() -> None:
    """SampleLimitEvent propagates into EvalSampleLimit on the sample."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            model_event = _make_model_event_dict("response")
            limit_event = _write_sample_limit_event_dict(
                type="token", limit=1000.0, message="hit"
            )

            _write_segment_zip(buffer_dir, 1, "sample1", 1, [model_event, limit_event])
            segments = [Segment(id=1, last_event_id=2, last_attachment_id=0)]
            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=segments,
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))

                summaries = json.loads(zf.read("summaries.json"))

            assert raw["limit"] == {
                "type": "token",
                "limit": 1000.0,
                "reason": "hit",
            }
            # a terminal summary's `limit` is authoritative in both directions, so
            # recovery must not stamp one onto it from a limit event: a scoped
            # limit caught by `apply_limits(catch_errors=True)` leaves an event
            # behind on a sample that went on to succeed
            assert "limit" not in summaries[0]
            assert "limit_reason" not in summaries[0]


async def test_streaming_recovery_prefers_limit_event_matching_summary() -> None:
    """A scoring-phase operator interrupt must not mask the limit that halted.

    The transcript ends with a limit-less operator event (run.py, scoring
    phase), but the summary says the sample was halted by a message limit —
    so the body must be rebuilt from the earlier matching event, not the last.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            _write_segment_zip(
                buffer_dir,
                1,
                "sample1",
                1,
                [
                    _write_sample_limit_event_dict(
                        type="message", limit=50.0, message="Message limit exceeded"
                    ),
                    _write_sample_limit_event_dict(
                        type="operator",
                        limit=None,
                        message="Unable to score sample due to operator interruption",
                    ),
                ],
            )
            manifest = Manifest(
                samples=[
                    SampleManifest(
                        summary=_make_summary(
                            id="sample1", epoch=1, completed=True, limit="message"
                        ),
                        segments=[1],
                    )
                ],
                segments=[Segment(id=1, last_event_id=2, last_attachment_id=0)],
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))

            assert raw["limit"] == {
                "type": "message",
                "limit": 50.0,
                "reason": "Message limit exceeded",
            }


async def test_streaming_recovery_leaves_in_progress_summary_limit_unset() -> None:
    """An in-progress sample's summary is not seeded from a limit event.

    Nothing in the transcript distinguishes the limit that halted a sample from
    a scoped one caught by `apply_limits(catch_errors=True)`, so the cheap
    authoritative index stays unset rather than carrying a guess.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            limit_event = _write_sample_limit_event_dict(
                type="token", limit=1000.0, message="hit"
            )
            _write_segment_zip(
                buffer_dir,
                1,
                "sample1",
                1,
                [_make_model_event_dict("response"), limit_event],
            )
            # completed_at unset => classified in-progress by the recovery buffer
            manifest = Manifest(
                samples=[
                    SampleManifest(
                        summary=_make_summary(id="sample1", epoch=1, completed=False),
                        segments=[1],
                    )
                ],
                segments=[Segment(id=1, last_event_id=2, last_attachment_id=0)],
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            output_path = os.path.join(temp_dir, "test-recovered.eval")
            await recover_eval_log_async(
                eval_path,
                output=output_path,
                cleanup=False,
                _db_dir=os.path.join(temp_dir, "empty_db_dir"),
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))
                summaries = json.loads(zf.read("summaries.json"))

            # the body keeps the best-effort reconstruction...
            assert raw["limit"] == {
                "type": "token",
                "limit": 1000.0,
                "reason": "hit",
            }
            # ...but the summary does not inherit the guess
            assert "limit" not in summaries[0]
            assert "limit_reason" not in summaries[0]


async def _recover_operator_limit_sample(
    temp_dir: str, summary_limit: str | None
) -> dict:
    """Recover a sample whose only limit event is a limit-less operator interrupt."""
    eval_path = os.path.join(temp_dir, "test.eval")
    buffer_dir = os.path.join(temp_dir, ".buffer", "test")
    os.makedirs(buffer_dir, exist_ok=True)

    # the operator interrupt event (run.py) records no numeric limit
    limit_event = _write_sample_limit_event_dict(
        type="operator",
        limit=None,
        message="Sample completed: interrupted by operator",
    )
    _write_segment_zip(
        buffer_dir, 1, "sample1", 1, [_make_model_event_dict("response"), limit_event]
    )
    summary = _make_summary(id="sample1", epoch=1, completed=True, limit=summary_limit)
    manifest = Manifest(
        samples=[SampleManifest(summary=summary, segments=[1])],
        segments=[Segment(id=1, last_event_id=2, last_attachment_id=0)],
    )
    with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
        f.write(manifest.model_dump_json())
    with open(os.path.join(buffer_dir, ".keep"), "w") as f:
        pass

    _write_crashed_eval(eval_path)
    output_path = os.path.join(temp_dir, "test-recovered.eval")
    await recover_eval_log_async(
        eval_path,
        output=output_path,
        cleanup=False,
        _db_dir=os.path.join(temp_dir, "empty_db_dir"),
    )

    with ZipFile(output_path, "r") as zf:
        sample_names = [
            n for n in zf.namelist() if n.startswith("samples/") and n.endswith(".json")
        ]
        return json.loads(zf.read(sample_names[0]))


async def test_streaming_recovery_captures_limitless_operator_limit() -> None:
    """A scored operator interrupt recovers its limit despite carrying no number."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            raw = await _recover_operator_limit_sample(
                temp_dir, summary_limit="operator"
            )

            assert raw["limit"] == {
                "type": "operator",
                "limit": 1,
                "reason": "Sample completed: interrupted by operator",
            }


async def test_streaming_recovery_skips_operator_limit_when_not_scored() -> None:
    """The same event under `--action error`/`cancel` must not become a limit.

    All three interrupt actions emit the identical limit-less operator event, but
    only "score" records an `EvalSampleLimit` — the others record an error. The
    terminal summary is what distinguishes them.
    """
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            raw = await _recover_operator_limit_sample(temp_dir, summary_limit=None)

            assert raw["limit"] is None


def _write_segment_zip_with_event_ids(
    dir_path: str,
    segment_id: int,
    sample_id: str | int,
    epoch: int,
    rows: list[tuple[str, dict]],
    *,
    row_id_start: int = 1,
) -> None:
    """Write a segment ZIP file with explicit (event_id, event_dict) rows."""
    sample_data = SampleData(
        events=[
            EventData(
                id=row_id_start + i,
                event_id=event_id,
                sample_id=str(sample_id),
                epoch=epoch,
                event=ev,
            )
            for i, (event_id, ev) in enumerate(rows)
        ],
        attachments=[],
    )
    zip_path = os.path.join(dir_path, segment_name(segment_id))
    with ZipFile(zip_path, "w") as zf:
        zf.writestr(
            segment_file_name(sample_id, epoch),
            json.dumps(to_jsonable_python(sample_data, exclude_none=True)),
        )


async def test_streaming_recovery_dedups_cross_segment_event_ids() -> None:
    """Pending and resolved rows of one event collapse across segments."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            shared_uuid = "uuid-cross-segment"

            pending_event = ModelEvent(
                model="mockllm/model",
                input=[ChatMessageUser(content="test input")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput(),
                pending=True,
            )
            pending_event.uuid = shared_uuid
            pending_dict = to_jsonable_python(pending_event, exclude_none=True)

            resolved_event = ModelEvent(
                model="mockllm/model",
                input=[ChatMessageUser(content="test input")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput.from_content(
                    model="mockllm/model", content="resolved content"
                ),
                pending=None,
            )
            resolved_event.uuid = shared_uuid
            resolved_dict = to_jsonable_python(resolved_event, exclude_none=True)

            _write_segment_zip_with_event_ids(
                buffer_dir, 1, "sample1", 1, [(shared_uuid, pending_dict)]
            )
            _write_segment_zip_with_event_ids(
                buffer_dir,
                2,
                "sample1",
                1,
                [(shared_uuid, resolved_dict)],
                row_id_start=2,
            )

            segments = [
                Segment(id=1, last_event_id=1, last_attachment_id=0),
                Segment(id=2, last_event_id=2, last_attachment_id=0),
            ]
            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1, 2])],
                segments=segments,
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            read_log = await read_eval_log_async(output_path)
            assert read_log.samples is not None
            [read_sample] = read_log.samples

            model_events = [e for e in read_sample.events if isinstance(e, ModelEvent)]
            assert len(model_events) == 1, (
                f"Expected single deduped ModelEvent, got {len(model_events)}"
            )
            [me] = model_events
            assert me.pending is None
            assert me.output.choices[0].message.text == "resolved content"


async def test_streaming_recovery_empty_pools_emits_null_events_data() -> None:
    """events_data must be the literal null (key present) when pools are empty."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            eval_path = os.path.join(temp_dir, "test.eval")
            buffer_dir = os.path.join(temp_dir, ".buffer", "test")
            os.makedirs(buffer_dir, exist_ok=True)

            # A single segment with no events → empty pools
            _write_segment_zip(buffer_dir, 1, "sample1", 1, events=[])
            segments = [Segment(id=1, last_event_id=0, last_attachment_id=0)]
            summary = _make_summary(id="sample1", epoch=1, completed=True)
            manifest = Manifest(
                samples=[SampleManifest(summary=summary, segments=[1])],
                segments=segments,
            )
            with open(os.path.join(buffer_dir, "manifest.json"), "w") as f:
                f.write(manifest.model_dump_json())
            with open(os.path.join(buffer_dir, ".keep"), "w") as f:
                pass

            _write_crashed_eval(eval_path)
            db_dir = os.path.join(temp_dir, "empty_db_dir")
            output_path = os.path.join(temp_dir, "test-recovered.eval")

            await recover_eval_log_async(
                eval_path, output=output_path, cleanup=False, _db_dir=db_dir
            )

            with ZipFile(output_path, "r") as zf:
                sample_names = [
                    n
                    for n in zf.namelist()
                    if n.startswith("samples/") and n.endswith(".json")
                ]
                raw = json.loads(zf.read(sample_names[0]))

            assert "events_data" in raw
            assert raw["events_data"] is None


def _upload_tree(s3: Any, local_dir: str, prefix: str) -> list[str]:
    keys = []
    for root, _, files in os.walk(local_dir):
        for name in files:
            path = os.path.join(root, name)
            key = f"{prefix}/{os.path.relpath(path, local_dir)}"
            s3.upload_file(path, "test-bucket", key)
            keys.append(key)
    return sorted(keys)


def _s3_keys(s3: Any, prefix: str) -> list[str]:
    listed = s3.list_objects_v2(Bucket="test-bucket", Prefix=prefix)
    return sorted(o["Key"] for o in listed.get("Contents", []))


# s3fs's `rm` and `mv` expand `?` in a literal key, so `jobs?1` matched `jobsA1`
@skip_if_trio
async def test_recover_s3_buffer_cleanup_keeps_a_neighbor_matching_a_question_mark(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3

    s3 = boto3.client("s3")
    eval_path, _ = _create_filestore_fixture(str(tmp_path), num_segments=2)
    _write_crashed_eval(eval_path)
    _upload_tree(s3, str(tmp_path), "jobs?1")
    neighbor = _upload_tree(s3, str(tmp_path), "jobsA1")

    async with AsyncFilesystem():
        await recover_eval_log_async(
            "s3://test-bucket/jobs?1/test.eval",
            cleanup=True,
            _db_dir=tmp_path / "empty_db_dir",
        )

    assert _s3_keys(s3, "jobs?1/.buffer/") == []
    assert _s3_keys(s3, "jobsA1/") == neighbor


# one DeleteObjects per listed batch, as s3fs `rm` sent, not a DeleteObject per key
def test_s3_buffer_cleanup_batches_deletes_and_keeps_a_neighbor(
    mock_s3: None,
) -> None:
    import boto3
    import shortuuid

    s3 = boto3.client("s3")
    root = f"batch-{shortuuid.uuid()}"
    names = [segment_name(i) for i in range(20)] + ["manifest.json", ".keep"]
    for prefix in (f"{root}/.buffer/run?1", f"{root}/.buffer/runA1"):
        for name in names:
            s3.put_object(Bucket="test-bucket", Key=f"{prefix}/{name}", Body=b"x")
    neighbor = _s3_keys(s3, f"{root}/.buffer/runA1/")

    buffer_dir = f"s3://test-bucket/{root}/.buffer/run?1"
    fs = filesystem(buffer_dir)
    fs.fs.find(buffer_dir)
    calls: list[str] = []

    def handler(model: Any, **_: Any) -> None:
        calls.append(model.name)

    fs.fs.s3.meta.events.register("before-call.s3", handler)
    try:
        assert cleanup_sample_buffer_filestore(buffer_dir, fs)
    finally:
        fs.fs.s3.meta.events.unregister("before-call.s3", handler)

    assert calls == ["ListObjectsV2", "DeleteObjects"]
    assert _s3_keys(s3, f"{root}/.buffer/run?1/") == []
    assert _s3_keys(s3, f"{root}/.buffer/runA1/") == neighbor


# s3fs `find` drops the leading '/', so cleanup removed `<root>/.buffer/run?1/`
@skip_if_trio
async def test_recover_s3a_leading_slash_key_keeps_another_runs_buffer(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3
    import shortuuid

    s3 = boto3.client("s3")
    root = f"slash-{shortuuid.uuid()}"
    _create_filestore_fixture(str(tmp_path / "src"), num_segments=2)
    _write_crashed_eval(str(tmp_path / "src" / "test.eval"))
    buffers: dict[str, list[str]] = {}
    for prefix in (f"/{root}", root):
        for path in sorted((tmp_path / "src").rglob("*")):
            if path.is_file():
                rel = path.relative_to(tmp_path / "src").as_posix()
                key = f"{prefix}/{rel.replace('test', 'run?1')}"
                s3.upload_file(str(path), "test-bucket", key)
        buffers[prefix] = _s3_keys(s3, f"{prefix}/.buffer/")

    async with AsyncFilesystem():
        recovered = await recover_eval_log_async(
            f"s3a://test-bucket//{root}/run?1.eval",
            output=str(tmp_path / "recovered.eval"),
            cleanup=True,
            _db_dir=tmp_path / "empty_db_dir",
        )

    assert recovered.samples is not None and len(recovered.samples) == 1
    for prefix, keys in buffers.items():
        assert keys and _s3_keys(s3, f"{prefix}/.buffer/") == keys


@skip_if_trio
async def test_recover_s3_overwrite_replaces_only_a_key_with_a_question_mark(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3

    s3 = boto3.client("s3")
    eval_path = str(tmp_path / "run.eval")
    _write_crashed_eval(eval_path)
    for key in ["logs/run?1.eval", "logs/runA1.eval"]:
        s3.upload_file(eval_path, "test-bucket", key)

    log = "s3://test-bucket/logs/run?1.eval"
    async with AsyncFilesystem():
        recovered = await recover_eval_log_async(
            log, overwrite=True, allow_no_buffer=True, _db_dir=tmp_path / "db"
        )
        assert recovered.location == log
        assert (await read_eval_log_async(log)).status == "error"

    assert _s3_keys(s3, "logs/") == ["logs/run?1.eval", "logs/runA1.eval"]
    neighbor = s3.get_object(Bucket="test-bucket", Key="logs/runA1.eval")
    assert neighbor["Body"].read() == Path(eval_path).read_bytes()


# the temporary log is written and copied by the native client; removing it
# through s3fs, configured for another endpoint, erased an unrelated object there
@skip_if_trio
async def test_recover_s3_overwrite_removes_the_temporary_log_where_it_was_written(
    mock_s3: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3

    S3FileSystem = importlib.import_module("s3fs").S3FileSystem
    native = boto3.client("s3")
    eval_path = str(tmp_path / "run.eval")
    _write_crashed_eval(eval_path)
    native.upload_file(eval_path, "test-bucket", "endpoints/plain.eval")
    with _separate_moto_server() as endpoint:
        conf = importlib.import_module("fsspec.config").conf
        monkeypatch.setitem(conf, "s3", {"endpoint_url": endpoint})
        S3FileSystem.clear_instance_cache()
        other = boto3.client("s3", endpoint_url=endpoint)
        other.create_bucket(
            Bucket="test-bucket",
            CreateBucketConfiguration={"LocationConstraint": "us-west-1"},
        )
        other.upload_file(eval_path, "test-bucket", "endpoints/plain.eval")
        unrelated = "endpoints/plain-recovered.eval"
        other.put_object(Bucket="test-bucket", Key=unrelated, Body=b"unrelated")
        log = "s3://test-bucket/endpoints/plain.eval"
        simulate_crashed_buffer_db(
            SampleBufferDatabase(log, create=True, db_dir=tmp_path / "db")
        )

        try:
            async with AsyncFilesystem():
                await recover_eval_log_async(
                    log, overwrite=True, cleanup=False, _db_dir=tmp_path / "db"
                )
        finally:
            S3FileSystem.clear_instance_cache()

        assert _s3_keys(native, "endpoints/") == ["endpoints/plain.eval"]
        kept = other.get_object(Bucket="test-bucket", Key=unrelated)
        assert kept["Body"].read() == b"unrelated"


@skip_if_trio
@pytest.mark.parametrize("access_point", [False, True], ids=["bucket", "access-point"])
async def test_recover_s3_overwrite_copies_a_large_log_in_parts(
    mock_s3: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    access_point: bool,
) -> None:
    import boto3
    import boto3.s3.inject
    from boto3.s3.transfer import TransferConfig
    from moto.s3.exceptions import S3ClientError
    from moto.s3.responses import S3Response
    from werkzeug.datastructures import Headers

    store = bucket = "test-bucket"
    if access_point:
        store, bucket = request.getfixturevalue("s3_access_point")

    def reject_copy_object(self: S3Response) -> None:
        raise S3ClientError("InvalidRequest", "object is larger than 5 GB")

    sources: list[str] = []
    upload_part_copy = S3Response.upload_part_copy

    def record_upload_part_copy(self: S3Response) -> Any:
        source = unquote(self.headers["x-amz-copy-source"])
        sources.append(source)
        # moto reads the source's bucket up to the first '/'
        self.headers = Headers(self.headers)
        self.headers["x-amz-copy-source"] = source.replace(
            f"{store}/object/", f"{bucket}/"
        )
        return upload_part_copy(self)

    # stand in for a log over S3's 5 GB single-CopyObject limit
    monkeypatch.setattr("s3fs.core.MANAGED_COPY_THRESHOLD", 0)
    monkeypatch.setattr(
        boto3.s3.inject,
        "TransferConfig",
        functools.partial(TransferConfig, multipart_threshold=1),
    )
    monkeypatch.setattr(S3Response, "copy_object", reject_copy_object)
    monkeypatch.setattr(S3Response, "upload_part_copy", record_upload_part_copy)

    s3 = boto3.client("s3")
    eval_path = str(tmp_path / "run.eval")
    _write_crashed_eval(eval_path)
    s3.upload_file(eval_path, bucket, "large/run.eval")

    log = f"s3://{store}/large/run.eval"
    async with AsyncFilesystem():
        await recover_eval_log_async(
            log, overwrite=True, allow_no_buffer=True, _db_dir=tmp_path / "db"
        )
        assert (await read_eval_log_async(log)).status == "error"

    # S3 names an access point's copy source `<arn>/object/<key>`
    prefix = f"{store}/object/large/" if access_point else f"{bucket}/large/"
    assert sources and all(source.startswith(prefix) for source in sources)
    listed = s3.list_objects_v2(Bucket=bucket, Prefix="large/")
    assert [obj["Key"] for obj in listed["Contents"]] == ["large/run.eval"]


# the recorder writes `logs/...` while s3fs copies, checks and removes `/logs/...`
@skip_if_trio
@pytest.mark.parametrize("name", ["run?1", "run#1"])
@pytest.mark.parametrize("overwrite", [False, True])
async def test_recover_s3_refuses_a_leading_slash_key_with_a_selector_character(
    mock_s3: None, tmp_path: Path, name: str, overwrite: bool
) -> None:
    import boto3
    import shortuuid

    s3 = boto3.client("s3")
    root = f"slash-{shortuuid.uuid()}"
    eval_path = str(tmp_path / "run.eval")
    _write_crashed_eval(eval_path)
    keys = [f"{root}/{name}.eval", f"/{root}/{name}.eval"]
    for key in keys:
        s3.upload_file(eval_path, "test-bucket", key)
    # an unrelated object at the slash-prefixed temporary name
    keys.append(f"/{root}/{name}-recovered.eval")
    s3.put_object(Bucket="test-bucket", Key=keys[-1], Body=b"unrelated")
    before = {
        key: s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() for key in keys
    }

    async with AsyncFilesystem():
        with pytest.raises(RecoveryNotAvailable, match="leading slash"):
            await recover_eval_log_async(
                f"s3://test-bucket//{root}/{name}.eval",
                overwrite=overwrite,
                allow_no_buffer=True,
                _db_dir=tmp_path / "db",
            )

    assert sorted(_s3_keys(s3, f"{root}/") + _s3_keys(s3, f"/{root}/")) == sorted(keys)
    for key, body in before.items():
        assert s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() == body


# fsspec 2024.2.0 expands '?' in the key it opens, so `jobs?1` read the
# buffer of `jobs-1`, which sorts first, and then deleted its own
@skip_if_trio
async def test_recover_s3_buffer_reads_only_its_own_question_mark_key(
    mock_s3: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3
    import shortuuid

    # `fsspec.open` on later releases expands as 2024.2.0 does by default
    monkeypatch.setattr("fsspec.core.DEFAULT_EXPAND", True, raising=False)
    s3 = boto3.client("s3")
    root = f"qm-{shortuuid.uuid()}"
    own, other = tmp_path / "own", tmp_path / "other"
    for path, sample_id, num_segments in ((own, "own", 2), (other, "other", 3)):
        path.mkdir()
        eval_path, _ = _create_filestore_fixture(
            str(path), num_segments=num_segments, sample_id=sample_id
        )
        _write_crashed_eval(eval_path, sample_ids=[sample_id])
    _upload_tree(s3, str(own), f"{root}/jobs?1")
    neighbor = _upload_tree(s3, str(other), f"{root}/jobs-1")

    async with AsyncFilesystem():
        log = await recover_eval_log_async(
            f"s3://test-bucket/{root}/jobs?1/test.eval",
            output=str(tmp_path / "recovered.eval"),
            cleanup=True,
            _db_dir=tmp_path / "empty_db_dir",
        )

    assert log.samples is not None
    assert [sample.id for sample in log.samples] == ["own"]
    assert len(log.samples[0].events) == 2
    assert _s3_keys(s3, f"{root}/jobs?1/.buffer/") == []
    assert _s3_keys(s3, f"{root}/jobs-1/") == neighbor
