"""Tests for the checkpoint source copy (``copy_source_payload``).

One sample's checkpoint dir in another eval is copied into this eval's
checkpoints dir once per epoch, leaving out the checkpoint files above
the chosen checkpoint, and each copy gets a ``source.json`` record of
where it came from.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.util import CheckpointSource
from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.schemas import (
    Checkpoint,
    CheckpointSourceRecord,
    SnapshotDetails,
)
from inspect_ai.util._checkpoint._resume_copy import (
    copy_source_payload,
    read_source_record,
)

S3_BUCKET = "s3://test-bucket"


def _checkpoint_json(checkpoint_id: int) -> str:
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        trigger="turn",
        turn=checkpoint_id,
        created_at=datetime(2026, 5, 17, 18, 0, tzinfo=timezone.utc),
        duration_ms=10,
        size_bytes=100 + checkpoint_id,
        host=SnapshotDetails(
            snapshot_id=f"snap-{checkpoint_id}",
            size_bytes=100 + checkpoint_id,
            duration_ms=10,
        ),
        sandboxes={},
    ).model_dump_json()


def _src(
    tmp_path: Path,
    *,
    sample_id: int | str = "s1",
    epoch: int = 1,
    checkpoint_id: int | None = None,
) -> CheckpointSource:
    return CheckpointSource(
        log=str(tmp_path / "logs" / "src.eval"),
        sample_id=sample_id,
        epoch=epoch,
        checkpoint_id=checkpoint_id,
    )


def _build_source(
    tmp_path: Path, *, segment: str = "s1__1", checkpoint_ids: list[int] | None = None
) -> Path:
    """A source sample dir: restic tree, a strategy storage area, context, checkpoints 1-5."""
    sample_dir = tmp_path / "logs" / "src.checkpoints" / segment
    (sample_dir / "restic" / "host" / "data").mkdir(parents=True)
    (sample_dir / "restic" / "host" / "config").write_bytes(b"host-config")
    (sample_dir / "restic" / "host" / "data" / "pack").write_bytes(b"pack")
    (sample_dir / "restic" / "restic-config.json").write_bytes(
        b'{"restic_password":"pw"}'
    )
    (sample_dir / "sandboxes" / "bulk" / "archive").mkdir(parents=True)
    (sample_dir / "sandboxes" / "bulk" / "archive" / "ckpt-00005.tar.gz").write_bytes(
        b"tarball"
    )
    (sample_dir / "context").mkdir()
    (sample_dir / "context" / "events.json").write_bytes(b"[]")
    for n in [1, 2, 3, 4, 5] if checkpoint_ids is None else checkpoint_ids:
        (sample_dir / f"ckpt-{n:05d}.json").write_text(_checkpoint_json(n))
    return sample_dir


def _files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


async def test_copies_to_every_epoch_cut_at_checkpoint(tmp_path: Path) -> None:
    source_dir = _build_source(tmp_path)
    dest = str(tmp_path / "new.checkpoints")

    resolved = await copy_source_payload(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1, 2, 3],
    )

    assert resolved == 3
    expected = {
        rel: content
        for rel, content in _files(source_dir).items()
        if rel not in {"context/events.json", "ckpt-00004.json", "ckpt-00005.json"}
    }
    for epoch in (1, 2, 3):
        d = Path(sample_checkpoints_dir(dest, "s1", epoch))
        assert sorted(p.name for p in d.glob("ckpt-*.json")) == [
            "ckpt-00001.json",
            "ckpt-00002.json",
            "ckpt-00003.json",
        ]
        assert not (d / "context").exists()
        assert (d / "restic" / "host" / "data" / "pack").read_bytes() == b"pack"
        record = await read_source_record(str(d))
        assert record is not None and record.checkpoint_id == 3
        assert {k: v for k, v in _files(d).items() if k != "source.json"} == expected


async def test_latest_when_checkpoint_id_omitted(tmp_path: Path) -> None:
    _build_source(tmp_path)
    dest = str(tmp_path / "new.checkpoints")

    resolved = await copy_source_payload(
        source=_src(tmp_path), destination_eval_dir=dest, epochs=[1]
    )

    assert resolved == 5
    d = Path(sample_checkpoints_dir(dest, "s1", 1))
    assert len(list(d.glob("ckpt-*.json"))) == 5
    record = await read_source_record(str(d))
    assert record is not None and record.checkpoint_id == 5


async def test_latest_skips_a_torn_newest_checkpoint(tmp_path: Path) -> None:
    """The latest committed checkpoint is the newest that parses; the torn one is left out."""
    source_dir = _build_source(tmp_path)
    (source_dir / "ckpt-00005.json").write_text("{")
    dest = str(tmp_path / "new.checkpoints")

    resolved = await copy_source_payload(
        source=_src(tmp_path), destination_eval_dir=dest, epochs=[1]
    )

    assert resolved == 4
    d = Path(sample_checkpoints_dir(dest, "s1", 1))
    assert sorted(p.name for p in d.glob("ckpt-*.json")) == [
        f"ckpt-{n:05d}.json" for n in [1, 2, 3, 4]
    ]


async def test_missing_checkpoint_id_raises(tmp_path: Path) -> None:
    _build_source(tmp_path)
    dest = tmp_path / "new.checkpoints"

    with pytest.raises(ValueError, match=r"checkpoint 9 not found in .*s1__1"):
        await copy_source_payload(
            source=_src(tmp_path, checkpoint_id=9),
            destination_eval_dir=str(dest),
            epochs=[1],
        )
    assert not dest.exists()


async def test_torn_checkpoint_file_raises(tmp_path: Path) -> None:
    source_dir = _build_source(tmp_path)
    (source_dir / "ckpt-00003.json").write_text("{")

    with pytest.raises(ValueError, match=r"checkpoint 3 in .*s1__1 does not parse"):
        await copy_source_payload(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
            epochs=[1],
        )


async def test_source_with_no_committed_checkpoint_raises(tmp_path: Path) -> None:
    _build_source(tmp_path, checkpoint_ids=[])

    with pytest.raises(ValueError, match=r"no committed checkpoint in .*s1__1"):
        await copy_source_payload(
            source=_src(tmp_path),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
            epochs=[1],
        )


async def test_missing_source_epoch_raises(tmp_path: Path) -> None:
    _build_source(tmp_path)

    with pytest.raises(ValueError, match=r"src\.checkpoints/s1__2"):
        await copy_source_payload(
            source=_src(tmp_path, epoch=2),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
            epochs=[1],
        )


async def test_source_is_unchanged(tmp_path: Path) -> None:
    _build_source(tmp_path)
    before = _files(tmp_path / "logs")

    await copy_source_payload(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=str(tmp_path / "new.checkpoints"),
        epochs=[1, 2],
    )

    assert _files(tmp_path / "logs") == before


async def test_destination_equal_to_the_source_is_refused(tmp_path: Path) -> None:
    _build_source(tmp_path)
    source_eval_dir = tmp_path / "logs" / "src.checkpoints"
    before = _files(tmp_path / "logs")

    with pytest.raises(ValueError, match=r"own checkpoints dir .*src\.checkpoints"):
        await copy_source_payload(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(source_eval_dir),
            epochs=[1, 2],
        )

    assert _files(tmp_path / "logs") == before
    assert [p.name for p in source_eval_dir.iterdir()] == ["s1__1"]


async def test_source_record_of_the_source_is_not_inherited(tmp_path: Path) -> None:
    """A source that was itself seeded from a source gets this copy's record, not its own."""
    source_dir = _build_source(tmp_path)
    (source_dir / "source.json").write_text(
        CheckpointSourceRecord(
            log="grandparent.eval", sample_id="g", epoch=1, checkpoint_id=2
        ).model_dump_json()
    )
    dest = str(tmp_path / "new.checkpoints")
    source = _src(tmp_path, checkpoint_id=3)

    await copy_source_payload(source=source, destination_eval_dir=dest, epochs=[1])

    assert await read_source_record(
        sample_checkpoints_dir(dest, "s1", 1)
    ) == CheckpointSourceRecord(
        log=source.log, sample_id="s1", epoch=1, checkpoint_id=3
    )


async def test_failed_copy_leaves_no_source_record(tmp_path: Path) -> None:
    """The record is written only once the payload is in place."""
    _build_source(tmp_path)
    dest = str(tmp_path / "new.checkpoints")
    d = Path(sample_checkpoints_dir(dest, "s1", 1))
    # a directory where a payload file must land makes that file's copy fail
    (d / "restic" / "host" / "config").mkdir(parents=True)

    with pytest.raises(OSError):
        await copy_source_payload(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=dest,
            epochs=[1],
        )

    assert not (d / "source.json").exists()


async def test_sample_id_needing_encoding(tmp_path: Path) -> None:
    _build_source(tmp_path, segment=f"{sample_dir_segment('a/b')}__1")
    dest = str(tmp_path / "new.checkpoints")

    await copy_source_payload(
        source=_src(tmp_path, sample_id="a/b", checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1],
    )

    d = Path(sample_checkpoints_dir(dest, "a/b", 1))
    assert d.parent == Path(dest)
    assert (d / "ckpt-00003.json").read_text() == _checkpoint_json(3)
    record = await read_source_record(str(d))
    assert record is not None and record.sample_id == "a/b"


async def test_local_source_to_s3_destination(tmp_path: Path, mock_s3: None) -> None:
    source_dir = _build_source(tmp_path)
    dest = f"{S3_BUCKET}/{tmp_path.name}.checkpoints"
    expected = {
        rel: content
        for rel, content in _files(source_dir).items()
        if rel not in {"context/events.json", "ckpt-00004.json", "ckpt-00005.json"}
    }

    async with AsyncFilesystem() as fs:
        await copy_source_payload(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=dest,
            epochs=[1, 2],
        )

        for epoch in (1, 2):
            d = sample_checkpoints_dir(dest, "s1", epoch)
            copied = {
                uri.removeprefix(f"{d}/"): await fs.read_file(uri)
                async for uri in fs.iter_files(d, recursive=True)
            }
            record = await read_source_record(d)
            assert record is not None and record.checkpoint_id == 3
            assert {k: v for k, v in copied.items() if k != "source.json"} == expected
