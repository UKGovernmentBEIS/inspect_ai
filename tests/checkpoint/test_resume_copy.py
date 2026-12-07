"""Tests for the startup copies (``_resume_copy``).

Local-fs coverage of ``copy_resume_payloads``: whole-attempt
replication and failure semantics. Interrupt safety lives one level
up — the copy runs before the destination log's first write, so a
failed copy means no log and the next retry falls back — which is why
these tests only assert copy behavior. The s3 legs of the underlying
copy helpers are covered in ``test_fs_copy_s3.py``.

``_source_seed.seed_from_source`` copies one sample's checkpoints dir in
another eval into this eval's checkpoints dir once per epoch, leaving
out the checkpoint files above the chosen checkpoint, and gives each
copy a ``source.json`` record of where it came from. Resume detection
reads that record to tell a resume from the source from a retry. The
payloads here are placeholder files, not restic repos, so the seed's
trim is stubbed out except in the tests of its refusals and of its
archive-strategy leg (with the host repo's restic calls stubbed); the
e2e tests in ``test_checkpoint_source_e2e.py`` cover it on real repos.
"""

from __future__ import annotations

import importlib
import shutil
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio
import pytest
from test_helpers.utils import skip_if_trio

import inspect_ai.util._checkpoint._resume_copy as resume_copy
import inspect_ai.util._checkpoint._source_seed as _source_seed
from inspect_ai._util._async import current_async_backend
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.util import CheckpointSource
from inspect_ai.util._checkpoint._layout import staging_dir
from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    read_source_record,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.schemas import (
    Checkpoint,
    CheckpointSourceRecord,
    SnapshotDetails,
)
from inspect_ai.util._checkpoint._layout.staging_dir import sample_staging_dir
from inspect_ai.util._checkpoint._repo_ops import checkpoint_tag
from inspect_ai.util._checkpoint._resume_copy import copy_resume_payloads
from inspect_ai.util._checkpoint._source_seed import (
    seed_from_source,
    trim_to_committed,
)
from inspect_ai.util._checkpoint.resume import resolve_resume_checkpoint

S3_BUCKET = "s3://test-bucket"

_MemoryFileSystem: Any = importlib.import_module(
    "fsspec.implementations.memory"
).MemoryFileSystem


@pytest.fixture(autouse=True)
def _no_trim(monkeypatch: pytest.MonkeyPatch) -> None:
    async def skip(sample_root: str, checkpoint_id: int) -> None:
        return None

    monkeypatch.setattr(_source_seed, "trim_to_committed", skip)


@pytest.fixture(autouse=True)
def _staging_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Staging dirs under this test's tmp dir, not the cache dir parallel tests share."""
    monkeypatch.setattr(
        staging_dir, "inspect_cache_dir", lambda subdir: tmp_path / "cache" / subdir
    )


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


def _build_payload(sample_dir: Path, *, checkpoint_ids: list[int]) -> None:
    """Materialize a complete sample payload.

    Host repo, a restic sandbox repo, an archive-strategy sandbox
    storage area, the restic config, the strategy pin, and the
    checkpoint files.
    """
    (sample_dir / "restic" / "host" / "data" / "ab").mkdir(parents=True)
    (sample_dir / "restic" / "host" / "config").write_text("host-config")
    (sample_dir / "restic" / "host" / "data" / "ab" / "cd").write_text("pack")
    (sample_dir / "restic" / "sandboxes" / "default").mkdir(parents=True)
    (sample_dir / "restic" / "sandboxes" / "default" / "config").write_text("sb-config")
    (sample_dir / "sandboxes" / "bulk" / "archive").mkdir(parents=True)
    (sample_dir / "sandboxes" / "bulk" / "archive" / "ckpt-00001.tar.gz").write_text(
        "tarball"
    )
    (sample_dir / "restic" / "restic-config.json").write_text(
        '{"restic_password":"pw"}'
    )
    (sample_dir / "restic" / "snapshot-strategies.json").write_text(
        '{"strategies":{"default":"restic-incremental","bulk":"archive"}}'
    )
    # the live host-context working dir: not payload (its committed
    # contents are in the host repo)
    (sample_dir / "context").mkdir()
    (sample_dir / "context" / "events.json").write_text("[]")
    for n in checkpoint_ids:
        (sample_dir / f"ckpt-{n:05d}.json").write_text(_checkpoint_json(n))


def _assert_payload_copied(dest: Path, *, checkpoint_ids: list[int]) -> None:
    assert (dest / "restic" / "host" / "config").read_text() == "host-config"
    assert (dest / "restic" / "host" / "data" / "ab" / "cd").read_text() == "pack"
    assert (
        dest / "restic" / "sandboxes" / "default" / "config"
    ).read_text() == "sb-config"
    assert (
        dest / "sandboxes" / "bulk" / "archive" / "ckpt-00001.tar.gz"
    ).read_text() == "tarball"
    assert (
        dest / "restic" / "restic-config.json"
    ).read_text() == '{"restic_password":"pw"}'
    assert (
        dest / "restic" / "snapshot-strategies.json"
    ).read_text() == '{"strategies":{"default":"restic-incremental","bulk":"archive"}}'
    for n in checkpoint_ids:
        assert (dest / f"ckpt-{n:05d}.json").read_text() == _checkpoint_json(n)
    assert not (dest / "context").exists()


async def test_copy_resume_payloads_replicates_every_sample_dir(
    tmp_path: Path,
) -> None:
    """Every sample dir the source has is copied — a complete archive.

    Completed samples' dirs are copied too: checkpoints are a permanent
    record (future work branches from arbitrary checkpoints), so each
    attempt with a log is a complete, self-contained archive.
    """
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1, 2])
    _build_payload(source_eval / "s2__1", checkpoint_ids=[1])
    dest_eval = tmp_path / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(source_eval),
        destination_eval_dir=str(dest_eval),
    )

    _assert_payload_copied(dest_eval / "s1__1", checkpoint_ids=[1, 2])
    _assert_payload_copied(dest_eval / "s2__1", checkpoint_ids=[1])


async def test_copy_resume_payloads_missing_source_eval_dir(tmp_path: Path) -> None:
    """A prior attempt that never checkpointed leaves no eval dir at all."""
    dest_eval = tmp_path / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(tmp_path / "never-existed.checkpoints"),
        destination_eval_dir=str(dest_eval),
    )

    # nothing to copy
    assert not any(dest_eval.iterdir())


async def test_copy_resume_payloads_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any copy failure propagates.

    The caller runs before the destination log's first write, so the
    raise means the attempt dies without a log and the next retry falls
    back to the newest log that exists.
    """
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    dest_eval = tmp_path / "new.checkpoints"

    async def failing_copy(
        source_dir: str, destination_dir: str, rels: list[str]
    ) -> list[str]:
        raise OSError("simulated transient failure")

    monkeypatch.setattr(resume_copy, "_copy_payload_data", failing_copy)

    with pytest.raises(OSError):
        await copy_resume_payloads(
            source_eval_dir=str(source_eval),
            destination_eval_dir=str(dest_eval),
        )


async def test_copy_resume_payloads_copies_incomplete_sample_dirs_verbatim(
    tmp_path: Path,
) -> None:
    """A sample dir is copied as whatever it holds; nothing is required.

    The copy has no opinion about a sample dir's shape: a dir whose
    provisioning died before `restic init` finished, or a storage area
    that is an empty directory, copies as-is (an empty dir contributes
    no files). Neither holds a committed checkpoint, so resume detection
    runs such a sample fresh — and neither can poison the source
    attempt.
    """
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    (source_eval / "s1__1" / "restic" / "sandboxes" / "torn").mkdir()
    (source_eval / "s2__1" / "restic").mkdir(parents=True)  # no restic/host
    (source_eval / "s2__1" / "restic" / "restic-config.json").write_text("{}")
    dest_eval = tmp_path / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(source_eval),
        destination_eval_dir=str(dest_eval),
    )

    _assert_payload_copied(dest_eval / "s1__1", checkpoint_ids=[1])
    assert not (dest_eval / "s1__1" / "restic" / "sandboxes" / "torn").exists()
    assert (dest_eval / "s2__1" / "restic" / "restic-config.json").read_text() == "{}"
    assert not list((dest_eval / "s2__1").glob("ckpt-*.json"))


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

    resolved = await seed_from_source(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1, 2, 3],
        log_location=str(tmp_path / "new.eval"),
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

    resolved = await seed_from_source(
        source=_src(tmp_path),
        destination_eval_dir=dest,
        epochs=[1],
        log_location=str(tmp_path / "new.eval"),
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

    resolved = await seed_from_source(
        source=_src(tmp_path),
        destination_eval_dir=dest,
        epochs=[1],
        log_location=str(tmp_path / "new.eval"),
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
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=9),
            destination_eval_dir=str(dest),
            epochs=[1],
            log_location=str(tmp_path / "new.eval"),
        )
    assert not dest.exists()


async def test_torn_checkpoint_file_raises(tmp_path: Path) -> None:
    source_dir = _build_source(tmp_path)
    (source_dir / "ckpt-00003.json").write_text("{")

    with pytest.raises(ValueError, match=r"checkpoint 3 in .*s1__1 does not parse"):
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
            epochs=[1],
            log_location=str(tmp_path / "new.eval"),
        )


async def test_source_with_no_committed_checkpoint_raises(tmp_path: Path) -> None:
    _build_source(tmp_path, checkpoint_ids=[])

    with pytest.raises(ValueError, match=r"no committed checkpoint in .*s1__1"):
        await seed_from_source(
            source=_src(tmp_path),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
            epochs=[1],
            log_location=str(tmp_path / "new.eval"),
        )


async def test_missing_source_epoch_raises(tmp_path: Path) -> None:
    _build_source(tmp_path)

    with pytest.raises(ValueError, match=r"src\.checkpoints/s1__2"):
        await seed_from_source(
            source=_src(tmp_path, epoch=2),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
            epochs=[1],
            log_location=str(tmp_path / "new.eval"),
        )


async def test_source_is_unchanged(tmp_path: Path) -> None:
    _build_source(tmp_path)
    before = _files(tmp_path / "logs")

    await seed_from_source(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=str(tmp_path / "new.checkpoints"),
        epochs=[1, 2],
        log_location=str(tmp_path / "new.eval"),
    )

    assert _files(tmp_path / "logs") == before


async def test_destination_equal_to_the_source_is_refused(tmp_path: Path) -> None:
    _build_source(tmp_path)
    source_eval_dir = tmp_path / "logs" / "src.checkpoints"
    before = _files(tmp_path / "logs")

    with pytest.raises(ValueError, match=r"own checkpoints dir .*src\.checkpoints"):
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(source_eval_dir),
            epochs=[1, 2],
            log_location=str(tmp_path / "new.eval"),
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

    await seed_from_source(
        source=source,
        destination_eval_dir=dest,
        epochs=[1],
        log_location=str(tmp_path / "new.eval"),
    )

    assert await read_source_record(
        sample_checkpoints_dir(dest, "s1", 1)
    ) == CheckpointSourceRecord(
        log=source.log, sample_id="s1", epoch=1, checkpoint_id=3
    )


async def test_a_stale_destination_dir_holds_only_the_seeded_copy(
    tmp_path: Path,
) -> None:
    source_dir = _build_source(tmp_path)
    dest = str(tmp_path / "new.checkpoints")
    for epoch in (1, 2):
        stale = Path(sample_checkpoints_dir(dest, "s1", epoch))
        (stale / "restic" / "host" / "data").mkdir(parents=True)
        (stale / "restic" / "host" / "data" / "stale").write_bytes(b"stale")
        (stale / "ckpt-00004.json").write_text(_checkpoint_json(4))

    await seed_from_source(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1, 2],
        log_location=str(tmp_path / "new.eval"),
    )

    expected = {
        rel: content
        for rel, content in _files(source_dir).items()
        if rel not in {"context/events.json", "ckpt-00004.json", "ckpt-00005.json"}
    }
    for epoch in (1, 2):
        d = Path(sample_checkpoints_dir(dest, "s1", epoch))
        assert {k: v for k, v in _files(d).items() if k != "source.json"} == expected


async def test_failed_copy_leaves_no_destination_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy failing part way removes every epoch's dir, complete or not."""
    _build_source(tmp_path)
    dest = tmp_path / "new.checkpoints"
    d = Path(sample_checkpoints_dir(str(dest), "s1", 2))
    copy_data = resume_copy._copy_payload_data

    async def fail_part_way_into_epoch_2(
        source_dir: str, destination_dir: str, rels: list[str]
    ) -> None:
        if Path(destination_dir) == d:
            await copy_data(source_dir, destination_dir, rels[:1])
            raise OSError("injected: epoch 2 copy failed")
        await copy_data(source_dir, destination_dir, rels)

    monkeypatch.setattr(resume_copy, "_copy_payload_data", fail_part_way_into_epoch_2)
    log_location = str(tmp_path / "new.eval")

    with pytest.raises(OSError, match="injected"):
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(dest),
            epochs=[1, 2, 3],
            log_location=log_location,
        )

    assert list(dest.iterdir()) == []
    assert not Path(sample_staging_dir(log_location, "s1", 1)).exists()


async def test_failed_copy_to_s3_leaves_no_object(
    tmp_path: Path, mock_s3: None
) -> None:
    """A later epoch's server-side copy failing removes every epoch's objects."""
    _build_source(tmp_path)
    dest = f"{S3_BUCKET}/{tmp_path.name}.checkpoints"
    log_location = str(tmp_path / "new.eval")

    def fail_epoch_3(request: Any, **kwargs: Any) -> None:
        if "/s1__3/" in request.url:
            raise RuntimeError("injected: epoch 3 copy failed")

    async with AsyncFilesystem() as fs:
        client = (
            await fs.s3_client_async()
            if current_async_backend() == "asyncio"
            else fs.s3_client()
        )
        client.meta.events.register("before-send.s3.CopyObject", fail_epoch_3)
        with pytest.raises(RuntimeError, match="injected"):
            await seed_from_source(
                source=_src(tmp_path, checkpoint_id=3),
                destination_eval_dir=dest,
                epochs=[1, 2, 3],
                log_location=log_location,
            )

        assert [uri async for uri in fs.iter_files(dest, recursive=True)] == []
    assert not Path(sample_staging_dir(log_location, "s1", 1)).exists()


class _CountingMemoryFileSystem(_MemoryFileSystem):
    """A remote stand-in (``countmem://``) that counts each file's opens for reading.

    ``on_read``, when set, is called with the path of each read.
    """

    protocol = ("countmem",)
    store: dict[str, Any] = {}
    pseudo_dirs = [""]
    cachable = False
    reads: Counter[str] = Counter()
    on_read: Callable[[str], None] | None = None

    @classmethod
    def _strip_protocol(cls, path: Any) -> Any:
        return super()._strip_protocol(str(path).replace("countmem://", "memory://", 1))

    def _open(self, path: str, mode: str = "rb", *args: Any, **kwargs: Any) -> Any:
        if "r" in mode:
            stripped = self._strip_protocol(path)
            self.reads[stripped] += 1
            on_read = type(self).on_read
            if on_read is not None:
                on_read(stripped)
        return super()._open(path, mode, *args, **kwargs)


@pytest.fixture
def counting_fs(monkeypatch: pytest.MonkeyPatch) -> type[_CountingMemoryFileSystem]:
    registry = importlib.import_module("fsspec.registry")._registry
    monkeypatch.setitem(registry, "countmem", _CountingMemoryFileSystem)
    monkeypatch.setattr(_CountingMemoryFileSystem, "store", {})
    monkeypatch.setattr(_CountingMemoryFileSystem, "pseudo_dirs", [""])
    monkeypatch.setattr(_CountingMemoryFileSystem, "reads", Counter())
    monkeypatch.setattr(_CountingMemoryFileSystem, "on_read", None)
    return _CountingMemoryFileSystem


def _remote_source(
    tmp_path: Path, counting_fs: type[_CountingMemoryFileSystem]
) -> tuple[CheckpointSource, dict[str, bytes]]:
    """``_build_source``'s files on ``countmem://``, cut at checkpoint 3; and the files."""
    files = _files(_build_source(tmp_path))
    remote = counting_fs()
    for rel, content in files.items():
        remote.pipe_file(f"/logs/src.checkpoints/s1__1/{rel}", content)
    source = CheckpointSource(
        log="countmem://logs/src.eval", sample_id="s1", checkpoint_id=3
    )
    return source, files


async def test_a_copy_stopped_part_way_has_no_source_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is written after the payload, so a partial dir never holds one.

    A cancelled copy is not cleaned up, so its partial dir stays.
    """
    _build_source(tmp_path)
    dest = tmp_path / "new.checkpoints"
    d = Path(sample_checkpoints_dir(str(dest), "s1", 1))
    copy_data = resume_copy._copy_payload_data

    with anyio.CancelScope() as scope:

        async def stop_part_way_into_the_first_epoch(
            source_dir: str, destination_dir: str, rels: list[str]
        ) -> None:
            if Path(destination_dir) == d:
                await copy_data(source_dir, destination_dir, rels[:1])
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            await copy_data(source_dir, destination_dir, rels)

        monkeypatch.setattr(
            resume_copy, "_copy_payload_data", stop_part_way_into_the_first_epoch
        )
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(dest),
            epochs=[1, 2],
            log_location=str(tmp_path / "new.eval"),
        )

    assert scope.cancelled_caught
    assert d.is_dir()
    assert not (d / "source.json").exists()


async def test_a_local_destination_gets_nothing_before_the_trim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build_source(tmp_path)
    dest = str(tmp_path / "new.checkpoints")
    log_location = str(tmp_path / "new.eval")
    first = Path(sample_checkpoints_dir(dest, "s1", 1))
    trimmed: list[tuple[str, int, bool]] = []

    async def record_the_destination(sample_root: str, checkpoint_id: int) -> None:
        trimmed.append((sample_root, checkpoint_id, first.exists()))

    monkeypatch.setattr(_source_seed, "trim_to_committed", record_the_destination)
    await seed_from_source(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1, 2],
        log_location=log_location,
    )

    assert trimmed == [(sample_staging_dir(log_location, "s1", 1), 3, False)]
    assert (first / "ckpt-00003.json").exists()


async def test_a_failed_trim_leaves_no_destination_or_staging_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build_source(tmp_path)
    dest = tmp_path / "new.checkpoints"
    log_location = str(tmp_path / "new.eval")

    async def fail(sample_root: str, checkpoint_id: int) -> None:
        raise ValueError("injected trim failure")

    monkeypatch.setattr(_source_seed, "trim_to_committed", fail)
    with pytest.raises(ValueError, match="injected trim failure"):
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(dest),
            epochs=[1, 2],
            log_location=log_location,
        )

    assert not dest.exists()
    assert not Path(sample_staging_dir(log_location, "s1", 1)).exists()


async def test_a_seed_into_a_local_dir_stopped_part_way_leaves_nothing(
    tmp_path: Path, counting_fs: type[_CountingMemoryFileSystem]
) -> None:
    source, _ = _remote_source(tmp_path, counting_fs)
    dest = tmp_path / "new.checkpoints"
    log_location = str(tmp_path / "new.eval")

    with anyio.CancelScope() as scope:

        def cancel_on_the_first_payload_read(path: str) -> None:
            # the chosen checkpoint is also read before the copy, to resolve it
            if not path.endswith("/ckpt-00003.json"):
                scope.cancel()

        counting_fs.on_read = cancel_on_the_first_payload_read
        await seed_from_source(
            source=source,
            destination_eval_dir=str(dest),
            epochs=[1, 2],
            log_location=log_location,
        )

    assert scope.cancelled_caught
    assert not dest.exists()
    assert not Path(sample_staging_dir(log_location, "s1", 1)).exists()


async def test_a_seed_into_s3_stopped_part_way_leaves_no_staging_dir(
    tmp_path: Path, counting_fs: type[_CountingMemoryFileSystem], mock_s3: None
) -> None:
    source, _ = _remote_source(tmp_path, counting_fs)
    log_location = f"{S3_BUCKET}/{tmp_path.name}.eval"
    staging = Path(sample_staging_dir(log_location, "s1", 1))
    staged: list[bool] = []

    with anyio.CancelScope() as scope:

        def cancel_on_the_first_payload_read(path: str) -> None:
            if not path.endswith("/ckpt-00003.json"):
                staged.append(staging.is_dir())
                scope.cancel()

        counting_fs.on_read = cancel_on_the_first_payload_read
        await seed_from_source(
            source=source,
            destination_eval_dir=f"{S3_BUCKET}/{tmp_path.name}.checkpoints",
            epochs=[1, 2],
            log_location=log_location,
        )

    assert scope.cancelled_caught
    # the copy was reading into the staging dir when it stopped
    assert staged and all(staged)
    assert not staging.exists()


@skip_if_trio
async def test_remote_source_into_s3_goes_through_the_work_dir(
    tmp_path: Path,
    counting_fs: type[_CountingMemoryFileSystem],
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, _ = _remote_source(tmp_path, counting_fs)
    read_file = AsyncFilesystem.read_file

    async def no_repo_reads(self: AsyncFilesystem, filename: str) -> bytes:
        assert not (filename.startswith("countmem://") and "/restic/" in filename)
        return await read_file(self, filename)

    monkeypatch.setattr(AsyncFilesystem, "read_file", no_repo_reads)
    log_location = "s3://test-bucket/logs/new.eval"
    await seed_from_source(
        source=source,
        destination_eval_dir="s3://test-bucket/logs/new.checkpoints",
        epochs=[1, 2],
        log_location=log_location,
    )
    assert not Path(sample_staging_dir(log_location, "s1", 1)).exists()


async def test_epochs_read_the_source_once(
    tmp_path: Path,
    mock_s3: None,
    counting_fs: type[_CountingMemoryFileSystem],
) -> None:
    source, files = _remote_source(tmp_path, counting_fs)
    dest = f"{S3_BUCKET}/{tmp_path.name}.checkpoints"
    expected = {
        rel: content
        for rel, content in files.items()
        if rel not in {"context/events.json", "ckpt-00004.json", "ckpt-00005.json"}
    }

    async with AsyncFilesystem() as fs:
        await seed_from_source(
            source=source,
            destination_eval_dir=dest,
            epochs=[1, 2, 3],
            log_location=str(tmp_path / "new.eval"),
        )
        copies = []
        for epoch in (1, 2, 3):
            d = sample_checkpoints_dir(dest, "s1", epoch)
            copies.append(
                {
                    uri.removeprefix(f"{d}/"): await fs.read_file(uri)
                    async for uri in fs.iter_files(d, recursive=True)
                }
            )

    # each payload file once, and the chosen checkpoint once more to resolve it
    assert counting_fs.reads == Counter(
        [f"/logs/src.checkpoints/s1__1/{rel}" for rel in expected]
        + ["/logs/src.checkpoints/s1__1/ckpt-00003.json"]
    )
    assert {k: v for k, v in copies[0].items() if k != "source.json"} == expected
    assert copies[0] == copies[1] == copies[2]


async def test_sample_id_needing_encoding(tmp_path: Path) -> None:
    _build_source(tmp_path, segment=f"{sample_dir_segment('a/b')}__1")
    dest = str(tmp_path / "new.checkpoints")

    await seed_from_source(
        source=_src(tmp_path, sample_id="a/b", checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1],
        log_location=str(tmp_path / "new.eval"),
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
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=dest,
            epochs=[1, 2],
            log_location=str(tmp_path / "new.eval"),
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


async def _seeded_eval_dir(tmp_path: Path) -> str:
    """This eval's checkpoints dir after seeding s1 epoch 1 from checkpoint 3."""
    _build_source(tmp_path)
    dest = str(tmp_path / "new.checkpoints")
    await seed_from_source(
        source=_src(tmp_path, checkpoint_id=3),
        destination_eval_dir=dest,
        epochs=[1],
        log_location=str(tmp_path / "new.eval"),
    )
    return dest


async def test_resume_origin_is_source_right_after_seeding(tmp_path: Path) -> None:
    dest = await _seeded_eval_dir(tmp_path)
    resume = await resolve_resume_checkpoint(dest, "s1", 1)
    assert resume is not None and resume.origin == "source"


async def test_resume_origin_is_retry_once_a_checkpoint_follows(
    tmp_path: Path,
) -> None:
    dest = await _seeded_eval_dir(tmp_path)
    d = Path(sample_checkpoints_dir(dest, "s1", 1))
    (d / "ckpt-00004.json").write_text(_checkpoint_json(4))
    resume = await resolve_resume_checkpoint(dest, "s1", 1)
    assert resume is not None and resume.origin == "retry"


async def test_resume_origin_is_retry_without_a_record(tmp_path: Path) -> None:
    dest = await _seeded_eval_dir(tmp_path)
    (Path(sample_checkpoints_dir(dest, "s1", 1)) / "source.json").unlink()
    resume = await resolve_resume_checkpoint(dest, "s1", 1)
    assert resume is not None and resume.origin == "retry"
    assert resume.source is None


async def test_trim_refuses_a_dir_with_no_committed_checkpoint(
    tmp_path: Path,
) -> None:
    source_dir = _build_source(tmp_path, checkpoint_ids=[])

    with pytest.raises(ValueError, match=r"no committed checkpoint in .*s1__1"):
        await trim_to_committed(str(source_dir), 1)


async def test_trim_refuses_a_dir_with_no_host_repo(tmp_path: Path) -> None:
    source_dir = _build_source(tmp_path)
    shutil.rmtree(source_dir / "restic" / "host")

    with pytest.raises(ValueError, match=r"no host restic repo in .*s1__1"):
        await trim_to_committed(str(source_dir), 5)


async def test_trim_refuses_an_unknown_strategy(tmp_path: Path) -> None:
    source_dir = _build_source(tmp_path, checkpoint_ids=[])
    checkpoint = Checkpoint.model_validate_json(_checkpoint_json(1))
    checkpoint.sandboxes = {
        "default": SnapshotDetails.model_validate(
            dict(snapshot_id="s", size_bytes=1, duration_ms=1, strategy="nope")
        )
    }
    (source_dir / "ckpt-00001.json").write_text(checkpoint.model_dump_json())

    with pytest.raises(ValueError, match=r"'nope'.* in .*s1__1"):
        await trim_to_committed(str(source_dir), 1)


def _archive_checkpoint_json(checkpoint_id: int) -> str:
    """``_checkpoint_json`` with sandbox ``bulk`` recorded as the archive strategy does."""
    checkpoint = Checkpoint.model_validate_json(_checkpoint_json(checkpoint_id))
    tag = checkpoint_tag(checkpoint_id)
    checkpoint.sandboxes = {
        "bulk": SnapshotDetails.model_validate(
            dict(
                snapshot_id=tag,
                size_bytes=7,
                duration_ms=1,
                strategy="archive",
                archive=f"{tag}.tar.gz",
                content_sha256="0" * 64,
                roots=["/root"],
            )
        )
    }
    return checkpoint.model_dump_json()


@pytest.fixture
def host_restic_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub the trim's restic calls on the host repo, and record them."""
    calls: list[str] = []

    async def restic() -> Path:
        return Path("restic")

    async def drop(restic: Path, repo: str, password: str, latest_id: int) -> None:
        calls.append(f"drop above {latest_id}")

    async def prune(restic: Path, repo: str, password: str) -> None:
        calls.append("prune")

    monkeypatch.setattr(_source_seed, "resolve_restic", restic)
    monkeypatch.setattr(_source_seed, "drop_orphan_snapshots", drop)
    monkeypatch.setattr(_source_seed, "prune_unreferenced_data", prune)
    return calls


async def test_trim_deletes_the_later_archives(
    tmp_path: Path, host_restic_calls: list[str]
) -> None:
    source_dir = _build_source(tmp_path, checkpoint_ids=[])
    archives = source_dir / "sandboxes" / "bulk" / "archive"
    (archives / "ckpt-00003.tar.gz").write_bytes(b"tarball")
    for n in [1, 2, 3]:
        (source_dir / f"ckpt-{n:05d}.json").write_text(_archive_checkpoint_json(n))

    await trim_to_committed(str(source_dir), 3)

    assert sorted(p.name for p in archives.iterdir()) == ["ckpt-00003.tar.gz"]
    assert host_restic_calls == ["drop above 3", "prune"]


async def test_a_checkpoint_file_holding_another_id_fails_the_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_restic_calls: list[str]
) -> None:
    """The host repo is cut at the chosen checkpoint, never at the id a file holds."""
    source_dir = _build_source(tmp_path)
    (source_dir / "ckpt-00003.json").write_text(_checkpoint_json(5))
    dest = tmp_path / "new.checkpoints"
    monkeypatch.setattr(_source_seed, "trim_to_committed", trim_to_committed)

    with pytest.raises(ValueError, match=r"in .*s1__1 records checkpoint 5, not 3"):
        await seed_from_source(
            source=_src(tmp_path, checkpoint_id=3),
            destination_eval_dir=str(dest),
            epochs=[1, 2],
            log_location=str(tmp_path / "new.eval"),
        )

    assert host_restic_calls == []
    assert not dest.exists()
