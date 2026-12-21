import errno
import hashlib
import json
import math
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from inspect_ai._util.file import filesystem
from inspect_ai.event import ScoreEvent
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._validate import validate_events
from inspect_ai.log._log import EvalSampleSummary
from inspect_ai.log._recorders.buffer import filestore as filestore_module
from inspect_ai.log._recorders.buffer import types as buffer_types_module
from inspect_ai.log._recorders.buffer.database import (
    SampleBufferDatabase,
    sync_to_filestore,
)
from inspect_ai.log._recorders.buffer.filestore import (
    SAMPLE_METADATA_IN_SUMMARY,
    Manifest,
    SampleBufferFilestore,
    SampleManifest,
    SampleSegment,
    Segment,
    SegmentFile,
    SharedBufferUnavailable,
    sample_segment_id,
)
from inspect_ai.log._recorders.buffer.types import SampleData, Samples
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.scorer import Score


@pytest.fixture
def db_and_filestore():
    """Creates a real SampleBufferDatabase and a real SampleBufferFilestore in a temporary directory, then yields them for tests to use.

    After the test finishes, the entire directory is cleaned up automatically.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        # 1) Create the database in tmpdir
        db_dir = Path(tmpdir)
        db_location = "testdb"  # Arbitrary name; used as the 'location' string
        db = SampleBufferDatabase(location=db_location, create=True, db_dir=db_dir)

        # 2) Create a filestore in a subdirectory
        filestore_dir = Path(tmpdir) / "filestore"
        filestore = SampleBufferFilestore(str(filestore_dir), create=True)

        yield (db, filestore)

        # No explicit cleanup needed; the TemporaryDirectory is removed afterward.


def test_sync_no_data(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    """If the database has no samples, syncing should create an empty manifest (with no samples, no segments)."""
    db, filestore = db_and_filestore

    # 1) Ensure the DB has no samples
    samples = db.get_samples()
    assert isinstance(samples, Samples)
    assert samples is None or len(samples.samples) == 0

    # 2) Sync
    sync_to_filestore(db, filestore)

    # 3) Read manifest from filestore
    manifest = filestore.read_manifest()
    assert manifest is not None, "Even if no data, we expect a manifest object"
    assert len(manifest.samples) == 0, "No samples in the manifest"
    assert len(manifest.segments) == 0, "No segments created"


def test_sync_one_sample(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    """Create one sample with some events, sync, and verify that exactly one segment is created in the filestore, containing the new data."""
    db, filestore = db_and_filestore

    # 1) Start a sample in the DB
    sample = EvalSampleSummary(id="s1", epoch=1, input="Hello", target="World")
    db.start_sample(sample)

    # 2) Log a couple of events
    event1 = SampleEvent(id="s1", epoch=1, event=InfoEvent(data="first event"))
    event2 = SampleEvent(id="s1", epoch=1, event=InfoEvent(data="second event"))
    db.log_events([event1, event2])

    # 3) Sync to filestore
    sync_to_filestore(db, filestore)

    # 4) Read manifest -> should have 1 sample, 1 segment
    manifest = filestore.read_manifest()
    assert manifest is not None
    assert len(manifest.samples) == 1
    assert manifest.samples[0].summary.id == "s1"
    assert manifest.samples[0].summary.epoch == 1

    assert len(manifest.segments) == 1, "Should have one new segment"
    segment = manifest.segments[0]
    # last_event_id should be at least 2 (event1, event2)
    assert segment["last_event_id"] >= 2
    assert segment["last_attachment_id"] == 0

    # 5) Check that filestore returns the sample in get_samples
    fs_samples = filestore.get_samples()
    assert isinstance(fs_samples, Samples)
    assert len(fs_samples.samples) == 1
    assert fs_samples.samples[0].id == "s1"

    # 6) Check that get_sample_data returns the events
    sample_data = filestore.get_sample_data("s1", 1)
    assert sample_data is not None
    assert len(sample_data.events) == 2
    msgs = [ev.event["data"] for ev in sample_data.events]
    assert msgs == ["first event", "second event"]


async def test_database_get_sample_data_async(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, _ = db_and_filestore
    db.start_sample(EvalSampleSummary(id="s1", epoch=1, input="in", target="out"))
    db.log_events([SampleEvent(id="s1", epoch=1, event=InfoEvent(data="first"))])
    data = await db.get_sample_data_async("s1", 1)
    assert data == db.get_sample_data("s1", 1)
    assert data is not None and len(data.events) == 1
    assert await db.get_sample_data_async(
        "s1", 1, after_event_id=data.events[0].id
    ) == SampleData(events=[], attachments=[])


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
def test_shared_buffer_replaces_hardlinked_segment(tmp_path: Path) -> None:
    log = tmp_path / "shared logs #1 %20" / "run.eval"
    run_dir = log.parent / ".buffer" / log.stem
    run_dir.mkdir(parents=True)
    reference = tmp_path / "reference"
    reference.write_bytes(b"reference data")
    (run_dir / "segment.1.zip").hardlink_to(reference)
    writer = SampleBufferFilestore(filesystem(str(log)).path_as_uri(str(log)))
    data = SampleData(events=[], attachments=[])
    writer.write_segment(1, [SegmentFile(id=1, epoch=1, data=data)])
    assert reference.read_bytes() == b"reference data"
    reader = SampleBufferFilestore(str(log), create=False)
    assert reader.read_segment_data(1, 1, 1) == data


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
@pytest.mark.parametrize("component", [".buffer", "run"])
def test_shared_buffer_refuses_linked_directories(
    tmp_path: Path, component: str
) -> None:
    logs = tmp_path / "logs"
    other = tmp_path / "other"
    logs.mkdir()
    other.mkdir()
    link = logs / ".buffer"
    if component == "run":
        link.mkdir()
        link = link / component
    link.symlink_to(other, target_is_directory=True)
    with pytest.raises(SharedBufferUnavailable):
        SampleBufferFilestore(str(logs / "run.eval")).write_manifest(Manifest())
    assert list(other.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
def test_shared_buffer_replaces_linked_sidecars(tmp_path: Path) -> None:
    writer = SampleBufferFilestore(str(tmp_path / "run.eval"))
    reference = tmp_path / "reference"
    reference.write_bytes(b"reference data")
    data = b'{"value":1}'
    digest = hashlib.sha256(data).hexdigest()
    metadata = Path(writer._sample_sidecar_file("metadata", "sample", 1, digest))
    store = Path(writer._sample_sidecar_file("store", "sample", 1, digest))
    writer.write_manifest(Manifest())
    for sidecar in (metadata, store):
        sidecar.symlink_to(reference)
    writer.write_sample_metadata("sample", 1, digest, data)
    writer.write_sample_store("sample", 1, digest, data)
    assert metadata.read_bytes() == store.read_bytes() == data
    assert reference.read_bytes() == b"reference data"


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
def test_live_sync_keeps_segment_and_manifest_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = str(tmp_path / "run.eval")
    db = SampleBufferDatabase(log, db_dir=tmp_path / "db")
    writer = SampleBufferFilestore(log)
    run = tmp_path / ".buffer" / "run"
    archived = run.with_name("archived")
    write_segment = writer.write_segment

    def archive_after_segment(segment: int, files: list[SegmentFile]) -> None:
        write_segment(segment, files)
        run.rename(archived)
        run.mkdir()

    try:
        db.start_sample(EvalSampleSummary(id=1, epoch=1, input="in", target="out"))
        db.log_events([SampleEvent(id=1, epoch=1, event=InfoEvent(data="first"))])
        sync_to_filestore(db, writer)
        db.log_events([SampleEvent(id=1, epoch=1, event=InfoEvent(data="second"))])
        with monkeypatch.context() as during_upload:
            during_upload.setattr(writer, "write_segment", archive_after_segment)
            sync_to_filestore(db, writer)
        reader = SampleBufferFilestore(str(tmp_path / "archived.eval"), create=False)
        data = reader.get_sample_data(1, 1)
        assert data is not None
        assert [event.event["data"] for event in data.events] == ["first", "second"]

        db.log_events([SampleEvent(id=1, epoch=1, event=InfoEvent(data="third"))])
        with pytest.raises(SharedBufferUnavailable, match="removed or replaced"):
            sync_to_filestore(db, writer)
        assert list(run.iterdir()) == []
        writer.cleanup()
        assert run.is_dir()
    finally:
        db.cleanup()


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
@pytest.mark.parametrize("lookup", ["os.open", "os.fstat", "os.stat"])
def test_shared_sync_stops_on_stale_directory_lookup(
    tmp_path: Path, lookup: str
) -> None:
    writer = SampleBufferFilestore(str(tmp_path / "run.eval"))
    writer.write_manifest(Manifest())
    with patch(lookup, side_effect=OSError(errno.ESTALE, "Stale file handle")):
        with pytest.raises(SharedBufferUnavailable, match="removed or replaced"):
            writer.verify_sync_directory()


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
def test_shared_buffer_honors_group_umask(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.symlink_to(tmp_path, target_is_directory=True)
    mask = os.umask(0o002)
    try:
        writer = SampleBufferFilestore(str(logs / "run.eval"))
        writer.write_manifest(Manifest())
        run = tmp_path / ".buffer" / "run"
        assert stat.S_IMODE(run.stat().st_mode) & 0o770 == 0o770
        manifest = run / "manifest.json"
        assert stat.S_IMODE(manifest.stat().st_mode) == 0o664
        manifest.chmod(0o640)
        writer.write_manifest(Manifest())
        assert stat.S_IMODE(manifest.stat().st_mode) == 0o640
        os.umask(0o077)
        writer.write_manifest(Manifest())
        assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    finally:
        os.umask(mask)


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
def test_shared_buffer_cleans_up_failed_publication(tmp_path: Path) -> None:
    writer = SampleBufferFilestore(str(tmp_path / "run.eval"))
    run = tmp_path / ".buffer" / "run"
    manifest = run / "manifest.json"
    manifest.mkdir(parents=True)
    with pytest.raises(OSError):
        writer.write_manifest(Manifest())
    assert {p.name for p in run.iterdir()} == {"manifest.json"}
    manifest.rmdir()
    writer.write_manifest(Manifest())
    assert writer.read_manifest() == Manifest()


@pytest.mark.skipif(os.name != "posix", reason="POSIX shared directory semantics")
def test_first_sync_refuses_linked_manifest(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, writer = db_and_filestore
    manifest = Path(writer._manifest_file())
    manifest.parent.mkdir(exist_ok=True, parents=True)
    manifest.symlink_to(manifest.with_name("absent"))
    with pytest.raises(SharedBufferUnavailable):
        sync_to_filestore(db, writer)
    assert manifest.is_symlink()


def test_sync_sample_metadata_outside_manifest_summary(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, filestore = db_and_filestore
    initial = {"world": {f"cell-{i}": {"active": True} for i in range(80)}}
    final = {"world": {**initial["world"], "solver-added": {"active": False}}}
    summary = EvalSampleSummary(
        id="s1",
        epoch=1,
        input="Hello",
        target="World",
        metadata=initial,
    )

    db.start_sample(summary)
    db.complete_sample(summary, sample_metadata=final)
    sync_to_filestore(db, filestore)
    final_manifest = filestore.read_manifest()
    assert final_manifest is not None
    assert final_manifest.samples[0].metadata_hash is not None
    assert final_manifest.samples[0].summary.metadata["world"] == (
        "Key removed from summary (> 1k)"
    )
    assert filestore.get_sample_metadata("s1", 1) == final


def test_sync_uses_exact_summary_metadata_without_sidecar(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, filestore = db_and_filestore
    metadata = {"source": "dataset"}
    summary = EvalSampleSummary(
        id="s1",
        epoch=1,
        input="Hello",
        target="World",
        metadata=metadata,
    )

    def fail_sidecar_write(*_args: object, **_kwargs: object) -> None:
        pytest.fail("exact summary metadata should not create a sidecar")

    monkeypatch.setattr(filestore, "write_sample_metadata", fail_sidecar_write)
    db.start_sample(summary)
    db.complete_sample(summary, sample_metadata=metadata)
    sync_to_filestore(db, filestore)
    sync_to_filestore(db, filestore)

    manifest = filestore.read_manifest()
    assert manifest is not None
    assert manifest.samples[0].metadata_hash == SAMPLE_METADATA_IN_SUMMARY
    assert filestore.get_sample_metadata("s1", 1) == metadata


def test_sync_in_progress_sample_does_not_read_metadata(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, filestore = db_and_filestore
    summary = EvalSampleSummary(id="s1", epoch=1, input="Hello", target="World")
    db.start_sample(summary)

    queries: list[str] = []
    with db._get_connection() as conn:
        conn.set_trace_callback(queries.append)
    try:
        sync_to_filestore(db, filestore)
    finally:
        with db._get_connection() as conn:
            conn.set_trace_callback(None)

    normalized = [" ".join(query.lower().split()) for query in queries]
    assert any(
        query.startswith("select sample_metadata_hash from samples")
        for query in normalized
    )
    assert not any(
        query.startswith("select sample_metadata from samples") for query in normalized
    )


def test_repeated_sync_reads_metadata_hash_without_loading_metadata(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, filestore = db_and_filestore
    metadata = {"payload": "x" * 10_000}
    summary = EvalSampleSummary(id="s1", epoch=1, input="Hello", target="World")

    db.start_sample(summary)
    db.complete_sample(summary, sample_metadata=metadata)
    sync_to_filestore(db, filestore)

    queries: list[str] = []
    with db._get_connection() as conn:
        conn.set_trace_callback(queries.append)
    try:
        sync_to_filestore(db, filestore)
    finally:
        with db._get_connection() as conn:
            conn.set_trace_callback(None)

    normalized = [" ".join(query.lower().split()) for query in queries]
    assert any(
        query.startswith("select sample_metadata_hash from samples")
        for query in normalized
    )
    assert not any(
        query.startswith("select sample_metadata from samples") for query in normalized
    )


def test_sync_hashes_metadata_json_that_is_written(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, filestore = db_and_filestore
    summary = EvalSampleSummary(id="s1", epoch=1, input="Hello", target="World")
    updated_json = '{"version":"new"}'
    updated_hash = hashlib.sha256(updated_json.encode("utf-8")).hexdigest()

    db.start_sample(summary)
    db.complete_sample(summary, sample_metadata={"version": "old"})
    monkeypatch.setattr(db, "_get_sample_metadata_json", lambda *_: updated_json)

    sync_to_filestore(db, filestore)

    manifest = filestore.read_manifest()
    assert manifest is not None
    assert manifest.samples[0].metadata_hash == updated_hash
    assert filestore.read_sample_metadata("s1", 1, manifest) == {"version": "new"}


@pytest.mark.parametrize("failure", ["hash_mismatch", "invalid_json"])
def test_read_sample_metadata_falls_back_on_invalid_sidecar(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []

    def capture_warning(msg: object, *args: object, **_kwargs: object) -> None:
        warnings.append(str(msg) % args if args else str(msg))

    monkeypatch.setattr(filestore_module.logger, "warning", capture_warning)
    monkeypatch.setattr(buffer_types_module.logger, "warning", capture_warning)
    db, filestore = db_and_filestore
    metadata = {"world": {f"cell-{i}": {"active": True} for i in range(80)}}
    summary = EvalSampleSummary(
        id="s1", epoch=1, input="Hello", target="World", metadata=metadata
    )

    db.start_sample(summary)
    db.complete_sample(summary, sample_metadata=metadata)
    sync_to_filestore(db, filestore)

    manifest = filestore.read_manifest()
    assert manifest is not None
    metadata_hash = manifest.samples[0].metadata_hash
    assert metadata_hash is not None
    if failure == "hash_mismatch":
        metadata_path = filestore._sample_sidecar_file(
            "metadata", "s1", 1, metadata_hash
        )
        Path(metadata_path).write_bytes(b"{}")
    else:
        invalid_json = b"{"
        metadata_hash = hashlib.sha256(invalid_json).hexdigest()
        filestore.write_sample_metadata("s1", 1, metadata_hash, invalid_json)
        manifest.samples[0].metadata_hash = metadata_hash
        filestore.write_manifest(manifest)

    assert filestore.get_sample_metadata("s1", 1) is None
    assert any(
        "Unable to read sample metadata for id=s1 epoch=1" in warning
        for warning in warnings
    )


def test_sync_multiple_samples(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    """Create multiple samples, each with events, sync once, and verify that they share a single new segment."""
    db, filestore = db_and_filestore

    # Create two samples
    s1 = EvalSampleSummary(id="A", epoch=1, input="inputA", target="targetA")
    s2 = EvalSampleSummary(id="B", epoch=1, input="inputB", target="targetB")
    db.start_sample(s1)
    db.start_sample(s2)

    event1 = SampleEvent(id="A", epoch=1, event=InfoEvent(data="A1"))
    event2 = SampleEvent(id="B", epoch=1, event=InfoEvent(data="B1"))
    db.log_events([event1, event2])

    # Sync
    sync_to_filestore(db, filestore)

    # Manifest => 2 samples, 1 segment
    manifest = filestore.read_manifest()
    assert manifest is not None
    assert len(manifest.samples) == 2
    assert len(manifest.segments) == 1

    # Each sample references that single segment
    seg_id = manifest.segments[0]["id"]
    for sm in manifest.samples:
        assert seg_id in {sample_segment_id(segment) for segment in sm.segments}

    # Filestore get_sample_data => each sample has its event
    data_a = filestore.get_sample_data("A", 1)
    data_b = filestore.get_sample_data("B", 1)
    assert data_a and data_b
    assert len(data_a.events) == 1
    assert len(data_b.events) == 1


def test_pending_segments_use_per_sample_maxima(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, filestore = db_and_filestore

    db.start_sample(EvalSampleSummary(id="a", epoch=1, input="in", target="out"))
    db.start_sample(EvalSampleSummary(id="b", epoch=1, input="in", target="out"))
    db.log_events(
        [
            SampleEvent(id="a", epoch=1, event=InfoEvent(data="a-one")),
            SampleEvent(id="b", epoch=1, event=InfoEvent(data="b-one")),
            SampleEvent(id="b", epoch=1, event=InfoEvent(data="b-two")),
        ]
    )

    sync_to_filestore(db, filestore)
    manifest = filestore.read_manifest()

    assert manifest is not None
    assert len(manifest.segments) == 1
    assert manifest.segments[0]["last_event_id"] == 3

    sample_a = next(s for s in manifest.samples if s.summary.id == "a")
    sample_b = next(s for s in manifest.samples if s.summary.id == "b")
    assert sample_a.segments == [
        SampleSegment(
            id=1,
            last_event_id=1,
            last_attachment_id=0,
            last_message_pool_id=0,
            last_call_pool_id=0,
        )
    ]
    assert sample_b.segments == [
        SampleSegment(
            id=1,
            last_event_id=3,
            last_attachment_id=0,
            last_message_pool_id=0,
            last_call_pool_id=0,
        )
    ]

    pending = filestore.get_pending_segments("a", 1, after_event_id=1)

    assert pending is not None
    assert pending.segments == []


def test_sync_continues_from_legacy_integer_segments(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, filestore = db_and_filestore

    db.start_sample(EvalSampleSummary(id="a", epoch=1, input="in", target="out"))
    db.log_events([SampleEvent(id="a", epoch=1, event=InfoEvent(data="old"))])

    legacy_manifest = Manifest(
        samples=[
            SampleManifest(
                summary=EvalSampleSummary(id="a", epoch=1, input="in", target="out"),
                segments=[1],
            )
        ],
        segments=[Segment(id=1, last_event_id=1, last_attachment_id=0)],
    )
    filestore.write_manifest(legacy_manifest)

    db.log_events([SampleEvent(id="a", epoch=1, event=InfoEvent(data="new"))])
    sync_to_filestore(db, filestore)
    manifest = filestore.read_manifest()

    assert manifest is not None
    sample = manifest.samples[0]
    assert sample.segments == [
        1,
        SampleSegment(
            id=2,
            last_event_id=2,
            last_attachment_id=0,
            last_message_pool_id=0,
            last_call_pool_id=0,
        ),
    ]
    assert [
        event.event["data"] for event in filestore.read_segment_data(2, "a", 1).events
    ] == ["new"]


def test_sync_removed_sample(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    """If a sample is removed from the DB, it should be removed from the manifest after sync. Existing segments remain, but the sample won't appear in the manifest."""
    db, filestore = db_and_filestore

    # Create two samples
    s1 = EvalSampleSummary(id="keep", epoch=1, input="x", target="y")
    s2 = EvalSampleSummary(id="remove", epoch=1, input="xx", target="yy")
    db.start_sample(s1)
    db.start_sample(s2)

    db.log_events(
        [
            SampleEvent(id="keep", epoch=1, event=InfoEvent(data="keep1")),
            SampleEvent(id="remove", epoch=1, event=InfoEvent(data="remove1")),
        ]
    )

    # First sync
    sync_to_filestore(db, filestore)
    m1 = filestore.read_manifest()
    assert m1 and len(m1.samples) == 2

    # Remove s2 from DB
    db.remove_samples([("remove", 1)])

    # Second sync
    sync_to_filestore(db, filestore)
    m2 = filestore.read_manifest()
    assert m2 and len(m2.samples) == 1
    # Only 'keep' remains
    assert m2.samples[0].summary.id == "keep"


def _log_attempt(db: SampleBufferDatabase, uuid: str, label: str) -> None:
    """Start sample ("s1", 1) and log an info event and a pooled model event."""
    db.start_sample(
        EvalSampleSummary(id="s1", epoch=1, input="x", target="y", uuid=uuid)
    )
    db.log_events(
        [
            SampleEvent(id="s1", epoch=1, event=InfoEvent(data=label)),
            SampleEvent(
                id="s1",
                epoch=1,
                event=ModelEvent(
                    model="test-model",
                    input=[ChatMessageUser(content=label)],
                    tools=[],
                    tool_choice="auto",
                    config=GenerateConfig(),
                    output=ModelOutput.from_content("test-model", "response"),
                ),
            ),
        ]
    )


def _synced_attempt(filestore: SampleBufferFilestore) -> tuple[list[str], list[str]]:
    """Info event data and the resolved model input contents a reader sees for ("s1", 1)."""
    sample_data = filestore.get_sample_data("s1", 1)
    assert sample_data is not None
    pool = [json.loads(entry.data) for entry in sample_data.message_pool]
    infos: list[str] = []
    inputs: list[str] = []
    for sample_event in sample_data.events:
        event = sample_event.event
        assert isinstance(event, dict)
        if event["event"] == "info":
            infos.append(cast(str, event["data"]))
        elif event["event"] == "model":
            for start, end in cast(list[list[int]], event["input_refs"]):
                inputs.extend(message["content"] for message in pool[start:end])
    return infos, inputs


@pytest.mark.parametrize(
    "restart_uuid",
    [
        pytest.param("uuid-1", id="retry-same-uuid"),
        pytest.param("uuid-2", id="requeue-new-uuid"),
    ],
)
def test_sync_restarted_sample_drops_previous_attempt_segments(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
    restart_uuid: str,
) -> None:
    """A sample removed and restarted with no sync in between keeps only the new attempt's segments."""
    db, filestore = db_and_filestore

    _log_attempt(db, "uuid-1", "attempt-1")
    sync_to_filestore(db, filestore)
    m1 = filestore.read_manifest()
    assert m1 is not None
    assert [sample_segment_id(s) for s in m1.samples[0].segments] == [1]

    # removal and restart with no sync in between
    db.remove_samples([("s1", 1)])
    _log_attempt(db, restart_uuid, "attempt-2")
    sync_to_filestore(db, filestore)

    m2 = filestore.read_manifest()
    assert m2 is not None
    assert len(m2.samples) == 1
    assert m2.samples[0].summary.uuid == restart_uuid
    assert [sample_segment_id(s) for s in m2.samples[0].segments] == [2]
    assert _synced_attempt(filestore) == (["attempt-2"], ["attempt-2"])

    # later syncs continue from the new attempt's segment
    db.log_events([SampleEvent(id="s1", epoch=1, event=InfoEvent(data="more"))])
    sync_to_filestore(db, filestore)
    m3 = filestore.read_manifest()
    assert m3 is not None
    assert [sample_segment_id(s) for s in m3.samples[0].segments] == [2, 3]
    assert _synced_attempt(filestore) == (["attempt-2", "more"], ["attempt-2"])


def test_sync_failure_keeps_removal_for_next_sync(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed sync does not lose a removal: the next sync still drops the previous attempt's segments."""
    db, filestore = db_and_filestore

    _log_attempt(db, "uuid-1", "attempt-1")
    sync_to_filestore(db, filestore)

    db.remove_samples([("s1", 1)])
    _log_attempt(db, "uuid-1", "attempt-2")

    def fail_write_manifest(manifest: Manifest) -> None:
        raise OSError("upload failed")

    with monkeypatch.context() as m:
        m.setattr(filestore, "write_manifest", fail_write_manifest)
        with pytest.raises(OSError, match="upload failed"):
            sync_to_filestore(db, filestore)

    sync_to_filestore(db, filestore)
    manifest = filestore.read_manifest()
    assert manifest is not None
    assert len(manifest.samples) == 1
    assert _synced_attempt(filestore) == (["attempt-2"], ["attempt-2"])


@pytest.mark.parametrize(
    "boundary", ["reading_manifest", "before_sample_data", "after_sample_data"]
)
@pytest.mark.parametrize(
    "restart_uuid",
    [
        pytest.param("uuid-1", id="retry-same-uuid"),
        pytest.param("uuid-2", id="requeue-new-uuid"),
    ],
)
def test_sync_overlapping_restart_publishes_no_mixed_attempt(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
    monkeypatch: pytest.MonkeyPatch,
    restart_uuid: str,
    boundary: str,
) -> None:
    """A removal and restart while a sync is reading never publishes a row mixing both attempts."""
    db, filestore = db_and_filestore

    _log_attempt(db, "uuid-1", "attempt-1")
    sync_to_filestore(db, filestore)

    def restart() -> None:
        db.remove_samples([("s1", 1)])
        _log_attempt(db, restart_uuid, "attempt-2")

    # the removal lands after the sync took the removal set: while it reads
    # the manifest, after it read the summaries, or after it read the data
    with monkeypatch.context() as m:
        if boundary == "reading_manifest":
            read_manifest = filestore.read_manifest

            def racing_read_manifest() -> Manifest | None:
                manifest = read_manifest()
                restart()
                return manifest

            m.setattr(filestore, "read_manifest", racing_read_manifest)
        else:
            get_sample_data = db.get_sample_data

            def racing_get_sample_data(**kwargs: Any) -> SampleData | None:
                if boundary == "before_sample_data":
                    restart()
                    return get_sample_data(**kwargs)
                data = get_sample_data(**kwargs)
                restart()
                return data

            m.setattr(db, "get_sample_data", racing_get_sample_data)

        sync_to_filestore(db, filestore)

    raced = filestore.read_manifest()
    assert raced is not None
    assert raced.samples == []
    assert filestore.get_sample_data("s1", 1) is None

    sync_to_filestore(db, filestore)
    manifest = filestore.read_manifest()
    assert manifest is not None
    assert len(manifest.samples) == 1
    assert manifest.samples[0].summary.uuid == restart_uuid
    assert _synced_attempt(filestore) == (["attempt-2"], ["attempt-2"])


@pytest.mark.parametrize("log_shared", [None, 0])
def test_removals_not_recorded_without_sync(
    tmp_path: Path, log_shared: int | None
) -> None:
    """A buffer with shared sync off keeps no record of the samples it removes."""
    db = SampleBufferDatabase(
        location=str(tmp_path / "test.eval"),
        db_dir=tmp_path / "db",
        log_shared=log_shared,
    )
    try:
        for i in range(3):
            db.start_sample(
                EvalSampleSummary(id=f"s{i}", epoch=1, input="x", target="y")
            )
        db.remove_samples([(f"s{i}", 1) for i in range(3)])
        assert db.take_removed_since_sync() == set()
    finally:
        db.cleanup()


def test_sync_incremental(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    """Demonstrate incremental sync. First, create a sample and log events; sync. Then log more events and sync again, ensuring a second segment is created containing only the new events."""
    db, filestore = db_and_filestore

    s1 = EvalSampleSummary(id="inc", epoch=1, input="foo", target="bar")
    db.start_sample(s1)

    # First batch
    db.log_events(
        [
            SampleEvent(id="inc", epoch=1, event=InfoEvent(data="1")),
            SampleEvent(id="inc", epoch=1, event=InfoEvent(data="2")),
        ]
    )

    # First sync
    sync_to_filestore(db, filestore)
    m1 = filestore.read_manifest()
    assert m1 and len(m1.segments) == 1
    seg1 = m1.segments[0]
    assert seg1["last_event_id"] >= 2

    # Second batch
    db.log_events(
        [
            SampleEvent(id="inc", epoch=1, event=InfoEvent(data="3")),
            SampleEvent(id="inc", epoch=1, event=InfoEvent(data="4")),
        ]
    )

    # Second sync
    sync_to_filestore(db, filestore)
    m2 = filestore.read_manifest()
    assert m2 and len(m2.segments) == 2
    seg2 = m2.segments[-1]
    assert seg2["id"] > seg1["id"]
    assert seg2["last_event_id"] >= 4

    # Confirm filestore returns all 4 events
    sample_data = filestore.get_sample_data("inc", 1)
    assert sample_data is not None


def test_sync_preserves_non_finite_score_values(
    db_and_filestore: tuple[SampleBufferDatabase, SampleBufferFilestore],
) -> None:
    db, filestore = db_and_filestore
    score = Score(value=[float("nan"), 1.0])
    db.start_sample(
        EvalSampleSummary(
            id="s1",
            epoch=1,
            input="Hello",
            target="World",
            scores={"listy": score},
        )
    )
    db.log_events(
        [
            SampleEvent(
                id="s1",
                epoch=1,
                event=ScoreEvent(score=score, scorer="listy"),
            )
        ]
    )

    sync_to_filestore(db, filestore)

    manifest = filestore.read_manifest()
    assert manifest is not None
    assert manifest.samples[0].summary.scores is not None
    manifest_value = manifest.samples[0].summary.scores["listy"].value
    assert isinstance(manifest_value, list)
    assert math.isnan(cast(float, manifest_value[0]))

    samples = filestore.get_samples()
    assert isinstance(samples, Samples)
    restored_samples = Samples.model_validate_json(samples.model_dump_json())
    assert restored_samples.samples[0].scores is not None
    sample_value = restored_samples.samples[0].scores["listy"].value
    assert isinstance(sample_value, list)
    assert math.isnan(cast(float, sample_value[0]))

    sample_data = filestore.get_sample_data("s1", 1)
    assert sample_data is not None
    restored_data = SampleData.model_validate_json(sample_data.model_dump_json())
    restored_events = validate_events([event.event for event in restored_data.events])
    assert isinstance(restored_events[0], ScoreEvent)
    event_value = restored_events[0].score.value
    assert isinstance(event_value, list)
    assert math.isnan(cast(float, event_value[0]))
