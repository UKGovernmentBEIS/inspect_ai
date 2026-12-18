"""Tests for the retry startup copy (``_resume_copy``).

Local-fs coverage of ``copy_resume_payloads``: whole-attempt
replication and failure semantics. Interrupt safety lives one level
up — the copy runs before the destination log's first write, so a
failed copy means no log and the next retry falls back — which is why
these tests only assert copy behavior. The s3 legs of the underlying
copy helpers are covered in ``test_fs_copy_s3.py``.
"""

from __future__ import annotations

import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from test_helpers.checkpoint import foreign_owner

import inspect_ai.util._checkpoint._resume_copy as resume_copy
from inspect_ai._util.nofollow import UnsafePathError
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    ensure_restic_config,
    ensure_sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails
from inspect_ai.util._checkpoint._resume_copy import copy_resume_payloads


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
    # only the top-level context dir is excluded
    (sample_dir / "sandboxes" / "bulk" / "context").mkdir()
    (sample_dir / "sandboxes" / "bulk" / "context" / "item").write_text("nested")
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
    assert (dest / "sandboxes" / "bulk" / "context" / "item").read_text() == "nested"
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


async def test_copy_resume_payloads_ignores_a_file_beside_sample_dirs(
    tmp_path: Path,
) -> None:
    """An ordinary file in the source eval dir is skipped; the sample dir copies."""
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    (source_eval / "notes.txt").write_text("x")
    dest_eval = tmp_path / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(source_eval), destination_eval_dir=str(dest_eval)
    )

    _assert_payload_copied(dest_eval / "s1__1", checkpoint_ids=[1])
    assert sorted(p.name for p in dest_eval.iterdir()) == ["s1__1"]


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
    # a file at a sample slot is not a sample dir; a dir at a checkpoint
    # file's name holds no files to copy
    (source_eval / "s3__1").write_text("")
    (source_eval / "s1__1" / "ckpt-00002.json").mkdir()
    dest_eval = tmp_path / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(source_eval),
        destination_eval_dir=str(dest_eval),
    )

    _assert_payload_copied(dest_eval / "s1__1", checkpoint_ids=[1])
    assert not (dest_eval / "s1__1" / "restic" / "sandboxes" / "torn").exists()
    assert (dest_eval / "s2__1" / "restic" / "restic-config.json").read_text() == "{}"
    assert not list((dest_eval / "s2__1").glob("ckpt-*.json"))
    assert not (dest_eval / "s3__1").exists()
    assert not (dest_eval / "s1__1" / "ckpt-00002.json").exists()


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")


@pytest.mark.parametrize(
    "link",
    [
        "s1__1/ckpt-00001.json",
        "s1__1/restic/host",
        "s2__1",
        "eval_dir",
        "dangling",
        "file_target",
    ],
)
async def test_copy_resume_payloads_refuses_links_in_source(
    tmp_path: Path, link: str
) -> None:
    """A link at a file or directory of the source tree fails the copy.

    A link directly in the source eval dir is refused before it is known to
    name a directory, so one to a file or to nothing fails too. The sample
    holding the link writes no payload, whatever another sample has copied.
    """
    outside = tmp_path / "outside"
    _build_payload(outside, checkpoint_ids=[1])
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    (source_eval / "s2__1").mkdir()
    if link == "eval_dir":
        source_eval.rename(tmp_path / "real.checkpoints")
        _symlink(source_eval, tmp_path / "real.checkpoints")
    elif link == "dangling":
        _symlink(source_eval / "s3__1", tmp_path / "missing")
    elif link == "file_target":
        _symlink(source_eval / "s3__1", outside / "ckpt-00001.json")
    else:
        at = source_eval / link
        if at.is_dir():
            shutil.rmtree(at)
        else:
            at.unlink()
        _symlink(at, outside.joinpath(*Path(link).parts[1:]))

    dest_eval = tmp_path / "new.checkpoints"
    with pytest.raises(UnsafePathError, match="it is a link"):
        await copy_resume_payloads(
            source_eval_dir=str(source_eval),
            destination_eval_dir=str(dest_eval),
        )
    offending = "s3__1" if link in ("dangling", "file_target") else link.split("/")[0]
    assert not [p for p in (dest_eval / offending).rglob("*") if p.is_file()]
    assert not (dest_eval / offending).is_symlink()


async def test_copy_resume_payloads_refuses_junction_at_source_sample_slot(
    tmp_path: Path,
) -> None:
    """The startup copy's own listing of the source eval dir refuses a junction."""
    if sys.platform != "win32":
        pytest.skip("directory junctions are Windows only")
    import _winapi

    outside = tmp_path / "outside"
    _build_payload(outside, checkpoint_ids=[1])
    source_eval = tmp_path / "old.checkpoints"
    source_eval.mkdir()
    _winapi.CreateJunction(str(outside), str(source_eval / "s1__1"))

    with pytest.raises(UnsafePathError, match="it is a link"):
        await copy_resume_payloads(
            source_eval_dir=str(source_eval),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
        )
    assert not (tmp_path / "new.checkpoints" / "s1__1").exists()


async def test_copy_resume_payloads_refuses_file_at_source_eval_dir(
    tmp_path: Path,
) -> None:
    source_eval = tmp_path / "old.checkpoints"
    source_eval.write_text("")

    with pytest.raises(UnsafePathError, match="not a directory"):
        await copy_resume_payloads(
            source_eval_dir=str(source_eval),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
        )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
async def test_copy_resume_payloads_refuses_non_regular_file(tmp_path: Path) -> None:
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    os.mkfifo(source_eval / "s1__1" / "restic" / "fifo")

    with pytest.raises(UnsafePathError, match="not a regular file"):
        await copy_resume_payloads(
            source_eval_dir=str(source_eval),
            destination_eval_dir=str(tmp_path / "new.checkpoints"),
        )


@pytest.mark.parametrize("level", ["eval", "sample"])
@pytest.mark.parametrize("existing", ["link", "file", "other_owner"])
async def test_copy_resume_payloads_refuses_unsafe_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str, existing: str
) -> None:
    """An existing destination eval or sample dir must be a directory of this user."""
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    outside = tmp_path / "outside"
    outside.mkdir()
    dest_eval = tmp_path / "new.checkpoints"
    if level == "sample":
        dest_eval.mkdir()
    target = dest_eval if level == "eval" else dest_eval / "s1__1"
    if existing == "link":
        _symlink(target, outside)
        match = "it is a link"
    elif existing == "file":
        target.write_text("")
        match = "not a directory"
    else:
        if os.name != "posix":
            pytest.skip("owners are checked on POSIX")
        target.mkdir()
        foreign_owner(monkeypatch, resume_copy, target)
        match = "owned by another user"

    with pytest.raises(UnsafePathError, match=match) as excinfo:
        await copy_resume_payloads(
            source_eval_dir=str(source_eval),
            destination_eval_dir=str(dest_eval),
        )
    assert str(target) in str(excinfo.value)
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="owners are checked on POSIX")
async def test_owner_is_checked_only_on_adopted_destination_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source of another owner is read, and dirs the copy creates are used.

    Every dir here reports another owner, as on storage with mapped
    ownership; none is an existing destination dir, so none is refused.
    """
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    dest_eval = tmp_path / "new.checkpoints"
    monkeypatch.setattr(os, "geteuid", lambda: tmp_path.stat().st_uid + 1)

    await copy_resume_payloads(
        source_eval_dir=str(source_eval), destination_eval_dir=str(dest_eval)
    )

    assert (dest_eval / "s1__1" / "ckpt-00001.json").is_file()


async def test_copy_resume_payloads_adopts_existing_dirs(tmp_path: Path) -> None:
    """Existing destination dirs of this user are used; an empty source dir adds nothing."""
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    (source_eval / "s2__1").mkdir()
    dest_eval = tmp_path / "new.checkpoints"
    (dest_eval / "s1__1").mkdir(parents=True)

    await copy_resume_payloads(
        source_eval_dir=str(source_eval), destination_eval_dir=str(dest_eval)
    )

    assert (dest_eval / "s1__1" / "ckpt-00001.json").is_file()
    assert not (dest_eval / "s2__1").exists()


@pytest.mark.parametrize(
    "existing", ["linked_dir", "linked_leaf", "unrelated", "context", "special"]
)
async def test_copy_payload_files_refuses_link_in_destination(
    tmp_path: Path, existing: str
) -> None:
    """A link anywhere in a local destination is refused before anything is copied.

    That includes a name the copy would not write, and ``context/``, which
    the copy skips in the source.
    """
    source = tmp_path / "old.checkpoints" / "s1__1"
    _build_payload(source, checkpoint_ids=[1])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    dest = tmp_path / "staging"
    dest.mkdir()
    if existing == "linked_dir":
        _symlink(dest / "restic", outside)
    elif existing == "linked_leaf":
        _symlink(dest / "ckpt-00001.json", outside / "kept")
    elif existing == "context":
        _symlink(dest / "context", outside)
    elif existing == "special":
        if not hasattr(os, "mkfifo"):
            pytest.skip("needs FIFOs")
        os.mkfifo(dest / "pipe")
    else:
        (dest / "notes").mkdir()
        _symlink(dest / "notes" / "other", outside)
    before = {
        p.relative_to(tmp_path).as_posix(): p.is_symlink() or p.read_bytes()
        for p in (dest, outside)
        for p in p.rglob("*")
        if p.is_symlink() or p.is_file()
    }

    match = "not a regular file" if existing == "special" else "it is a link"
    with pytest.raises(UnsafePathError, match=match):
        await resume_copy.copy_payload_files(str(source), str(dest))
    after = {
        p.relative_to(tmp_path).as_posix(): p.is_symlink() or p.read_bytes()
        for p in (dest, outside)
        for p in p.rglob("*")
        if p.is_symlink() or p.is_file()
    }
    assert after == before
    assert sorted(p.name for p in outside.iterdir()) == ["kept"]


async def test_copy_payload_files_checks_eval_dir_above_trailing_separator(
    tmp_path: Path,
) -> None:
    """A trailing separator on the destination still checks the eval dir above it."""
    source = tmp_path / "old.checkpoints" / "s1__1"
    _build_payload(source, checkpoint_ids=[1])
    outside = tmp_path / "outside"
    (outside / "s1__1").mkdir(parents=True)
    linked = tmp_path / "new.checkpoints"
    _symlink(linked, outside)

    with pytest.raises(UnsafePathError, match="it is a link"):
        await resume_copy.copy_payload_files(str(source), f"{linked / 's1__1'}/")
    assert list((outside / "s1__1").iterdir()) == []


@pytest.mark.parametrize("trailing", [False, True], ids=["plain", "trailing_sep"])
async def test_copy_payload_files_refuses_link_at_source_eval_dir(
    tmp_path: Path, trailing: bool
) -> None:
    """A direct sample copy checks the source eval dir above the sample dir.

    A trailing separator on the source does not move the check.
    """
    outside = tmp_path / "outside"
    _build_payload(outside / "s1__1", checkpoint_ids=[1])
    linked = tmp_path / "old.checkpoints"
    _symlink(linked, outside)
    destination = tmp_path / "new.checkpoints" / "s1__1"
    source = str(linked / "s1__1") + (os.sep if trailing else "")

    with pytest.raises(UnsafePathError, match="it is a link"):
        await resume_copy.copy_payload_files(source, str(destination))
    assert not destination.exists()


async def test_copy_resume_payloads_makes_destination_dir_on_other_filesystems(
    tmp_path: Path,
) -> None:
    """A destination on a non-S3 fsspec filesystem gets its eval dir created.

    Sample dirs there are left to the copy: an empty source sample dir
    creates nothing.
    """
    from inspect_ai._util.file import filesystem

    source_eval = tmp_path / "old.checkpoints"
    (source_eval / "s1__1").mkdir(parents=True)
    dest_eval = f"memory://{tmp_path.name}/new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(source_eval), destination_eval_dir=dest_eval
    )

    fs = filesystem(dest_eval).fs
    assert fs.isdir(dest_eval)
    assert not fs.exists(f"{dest_eval}/s1__1")


async def test_copy_resume_payloads_between_memory_dirs(tmp_path: Path) -> None:
    """A copy between two non-local dirs moves the payload and skips ``context/``."""
    from inspect_ai._util.file import filesystem

    source_eval = f"memory://{tmp_path.name}/old.checkpoints"
    dest_eval = f"memory://{tmp_path.name}/new.checkpoints"
    fs = filesystem(source_eval).fs
    files = {
        "s1__1/ckpt-00001.json": _checkpoint_json(1),
        "s1__1/restic/host/config": "host-config",
        "s1__1/context/events.json": "[]",
    }
    for rel, text in files.items():
        fs.pipe(f"{source_eval}/{rel}", text.encode())

    await copy_resume_payloads(
        source_eval_dir=source_eval, destination_eval_dir=dest_eval
    )

    assert fs.cat(f"{dest_eval}/s1__1/ckpt-00001.json").decode() == _checkpoint_json(1)
    assert fs.cat(f"{dest_eval}/s1__1/restic/host/config") == b"host-config"
    assert not fs.exists(f"{dest_eval}/s1__1/context")


@pytest.mark.parametrize("scheme", ["file://", "local://", "file:", "local:"])
@pytest.mark.parametrize("side", ["source", "destination"])
@pytest.mark.parametrize("entry_point", ["payloads", "payload_files"])
async def test_copy_refuses_local_uris(
    tmp_path: Path, scheme: str, side: str, entry_point: str
) -> None:
    """Each local side must be a plain path, not a local URI in any spelling."""
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    dest_eval = tmp_path / "new.checkpoints"
    source, destination = str(source_eval), str(dest_eval)
    if entry_point == "payload_files":
        source, destination = f"{source}/s1__1", f"{destination}/s1__1"
    if side == "source":
        source = f"{scheme}{source}"
    else:
        destination = f"{scheme}{destination}"

    with pytest.raises(ValueError, match="local URI"):
        if entry_point == "payloads":
            await copy_resume_payloads(
                source_eval_dir=source, destination_eval_dir=destination
            )
        else:
            await resume_copy.copy_payload_files(source, destination)
    assert not dest_eval.exists()


async def test_copied_sample_dirs_are_used_by_the_resumed_attempt(
    tmp_path: Path,
) -> None:
    """Hydration and a later retry of the sample write into the copied dir."""
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    dest_eval = tmp_path / "new.checkpoints"
    await copy_resume_payloads(
        source_eval_dir=str(source_eval), destination_eval_dir=str(dest_eval)
    )

    for _ in range(2):
        sample_dir = await ensure_sample_checkpoints_dir(str(dest_eval), "s1", 1)
        assert Path(sample_dir) == dest_eval / "s1__1"
        assert (await ensure_restic_config(sample_dir)).restic_password == "pw"
    assert (
        Path(await ensure_sample_checkpoints_dir(str(dest_eval), "s3", 1))
        == dest_eval / "s3__1"
    )


@pytest.mark.parametrize("entry", ["in_context", "context"])
async def test_copy_resume_payloads_skips_link_in_context(
    tmp_path: Path, entry: str
) -> None:
    """``context/`` is left out before entries are checked: a link there is not refused."""
    source_eval = tmp_path / "old.checkpoints"
    _build_payload(source_eval / "s1__1", checkpoint_ids=[1])
    outside = tmp_path / "outside"
    outside.mkdir()
    context = source_eval / "s1__1" / "context"
    if entry == "in_context":
        _symlink(context / "linked", outside)
    else:
        shutil.rmtree(context, ignore_errors=True)
        _symlink(context, outside)
    dest_eval = tmp_path / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(source_eval), destination_eval_dir=str(dest_eval)
    )

    assert (dest_eval / "s1__1" / "ckpt-00001.json").is_file()
    assert not (dest_eval / "s1__1" / "context").exists()
