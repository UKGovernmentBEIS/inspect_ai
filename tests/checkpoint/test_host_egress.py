"""Tests for the host egress (sample staging dir → remote sample checkpoints dir).

Local filesystems are the cleanest harness — ``AsyncFilesystem``'s
local path simply opens via fsspec's ``LocalFileSystem``, so a
``tmp_path``-based destination exercises the same code path as a
remote sample checkpoints dir minus the network.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from inspect_ai._util.nofollow import UnsafePathError, is_temp_name, temp_name
from inspect_ai.util._checkpoint._host_egress import (
    MANIFEST_FILENAME,
    _safe_order,
    host_egress,
    seed_manifest,
)
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    """Per-test staging dir.

    Pre-creates the context subdir so its contents are reliably
    excluded from the egress.
    """
    s = tmp_path / "staging"
    s.mkdir()
    (s / "context").mkdir()
    return s


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    d = tmp_path / "dest"
    d.mkdir()
    return d


def _write(p: Path, content: str = "x") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)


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


async def test_noop_when_no_files(staging: Path, dest: Path) -> None:
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    assert list(dest.iterdir()) == []
    assert not (staging / MANIFEST_FILENAME).exists()


async def test_ships_new_files_and_writes_manifest(staging: Path, dest: Path) -> None:
    _write(staging / "restic" / "host" / "config", "host-config")
    _write(staging / "restic" / "host" / "keys" / "abc", "host-key")
    _write(staging / "restic" / "host" / "data" / "ab" / "cdef", "pack-data")
    _write(staging / "restic" / "restic-config.json", '{"restic_password":"pwd"}')
    _write(staging / "ckpt-00001.json", _checkpoint_json(1))

    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    # Files at the destination
    assert (dest / "restic" / "host" / "config").read_text() == "host-config"
    assert (dest / "restic" / "host" / "keys" / "abc").read_text() == "host-key"
    assert (
        dest / "restic" / "host" / "data" / "ab" / "cdef"
    ).read_text() == "pack-data"
    assert (
        dest / "restic" / "restic-config.json"
    ).read_text() == '{"restic_password":"pwd"}'
    assert (dest / "ckpt-00001.json").read_text() == _checkpoint_json(1)

    # Manifest reflects shipment
    manifest = (staging / MANIFEST_FILENAME).read_text().splitlines()
    assert set(manifest) == {
        "restic/host/config",
        "restic/host/keys/abc",
        "restic/host/data/ab/cdef",
        "restic/restic-config.json",
        "ckpt-00001.json",
    }


async def test_excludes_context_subdir(staging: Path, dest: Path) -> None:
    _write(staging / "context" / "events.json", "events")
    _write(staging / "context" / "store.json", "store")
    _write(staging / "restic" / "host" / "config", "host-config")

    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    assert not (dest / "context").exists()
    assert (dest / "restic" / "host" / "config").is_file()
    manifest = (staging / MANIFEST_FILENAME).read_text().splitlines()
    assert "context/events.json" not in manifest


async def test_second_cycle_only_ships_new_files(staging: Path, dest: Path) -> None:
    _write(staging / "restic" / "host" / "config", "host-config")
    _write(staging / "ckpt-00001.json", _checkpoint_json(1))
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    # Tamper with what's already at the destination to prove the
    # second egress doesn't re-ship it.
    (dest / "restic" / "host" / "config").write_text("untouched-after-egress")

    _write(staging / "restic" / "host" / "data" / "ab" / "cd", "pack")
    _write(staging / "ckpt-00002.json", _checkpoint_json(2))
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    assert (dest / "restic" / "host" / "config").read_text() == "untouched-after-egress"
    assert (dest / "restic" / "host" / "data" / "ab" / "cd").read_text() == "pack"
    assert (dest / "ckpt-00002.json").read_text() == _checkpoint_json(2)


async def test_sandbox_repos_shipped(staging: Path, dest: Path) -> None:
    _write(staging / "restic" / "sandboxes" / "default" / "config", "sb-config")
    _write(
        staging / "restic" / "sandboxes" / "default" / "data" / "ab" / "cd", "sb-pack"
    )
    _write(staging / "ckpt-00001.json", "side")

    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    assert (dest / "restic" / "sandboxes" / "default" / "config").is_file()
    assert (dest / "restic" / "sandboxes" / "default" / "data" / "ab" / "cd").is_file()


async def test_host_egress_does_not_manifest_torn_future_checkpoint(
    staging: Path, dest: Path
) -> None:
    _write(staging / "restic" / "host" / "config", "host-config")
    _write(staging / "ckpt-00001.json", _checkpoint_json(1))
    _write(staging / "ckpt-00002.json", _checkpoint_json(2))
    _write(staging / "ckpt-00003.json", "{")
    _write(staging / "ckpt-00004.json", "{")

    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    manifest = (staging / MANIFEST_FILENAME).read_text().splitlines()
    assert "ckpt-00002.json" in manifest
    assert "ckpt-00003.json" not in manifest
    assert not (dest / "ckpt-00003.json").exists()

    _write(staging / "ckpt-00003.json", _checkpoint_json(3))
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    manifest = (staging / MANIFEST_FILENAME).read_text().splitlines()
    assert "ckpt-00003.json" in manifest
    assert "ckpt-00004.json" not in manifest
    assert (dest / "ckpt-00003.json").read_text() == _checkpoint_json(3)
    assert not (dest / "ckpt-00004.json").exists()

    _write(staging / "ckpt-00004.json", _checkpoint_json(4))
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    assert (dest / "ckpt-00004.json").read_text() == _checkpoint_json(4)


def test_safe_order_ships_checkpoint_file_last() -> None:
    files = [
        "ckpt-00001.json",
        "restic/host/snapshots/abc",
        "restic/host/data/ab/cd",
        "restic/host/index/ef",
        "restic/host/config",
        "restic/host/keys/key1",
        "restic/restic-config.json",
    ]
    ordered = _safe_order(files)
    # config + keys → data → index → snapshots → restic-config.json → checkpoint file
    assert ordered.index("restic/host/config") < ordered.index("restic/host/data/ab/cd")
    assert ordered.index("restic/host/keys/key1") < ordered.index(
        "restic/host/data/ab/cd"
    )
    assert ordered.index("restic/host/data/ab/cd") < ordered.index(
        "restic/host/index/ef"
    )
    assert ordered.index("restic/host/index/ef") < ordered.index(
        "restic/host/snapshots/abc"
    )
    assert ordered.index("restic/host/snapshots/abc") < ordered.index(
        "restic/restic-config.json"
    )
    assert ordered.index("restic/restic-config.json") < ordered.index("ckpt-00001.json")


def test_safe_order_checkpoint_file_last_across_multiple() -> None:
    files = ["ckpt-00001.json", "restic/host/data/ab", "ckpt-00002.json"]
    ordered = _safe_order(files)
    # Both checkpoint files come after the data file; within the
    # checkpoint tier, newest first — an interrupt mid-tier must leave
    # the latest checkpoint at the destination, never a stale prefix.
    assert ordered == [
        "restic/host/data/ab",
        "ckpt-00002.json",
        "ckpt-00001.json",
    ]


def test_seed_manifest_skips_torn_checkpoint_file(tmp_path: Path) -> None:
    """A pulled checkpoint file that doesn't parse is not recorded as shipped.

    The next fire re-uses that id; a manifest entry for the name would make
    the egress skip the valid file written under it.
    """
    staging = tmp_path / "staging"
    (staging / "restic" / "host").mkdir(parents=True)
    (staging / "restic" / "host" / "config").write_bytes(b"cfg")
    (staging / "ckpt-00001.json").write_bytes(b'{"checkpoint_id": 1, "torn')

    seed_manifest(str(staging), ["restic/host/config", "ckpt-00001.json"])

    manifest = (staging / MANIFEST_FILENAME).read_text().splitlines()
    assert manifest == ["restic/host/config"]


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "outside"
    d.mkdir()
    (d / "target").write_text("outside")
    return d


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")


async def test_egress_refuses_link_at_staged_file(
    staging: Path, dest: Path, outside: Path
) -> None:
    _write(staging / "restic" / "host" / "config")
    _symlink(staging / "restic" / "host" / "keys" / "k1", outside / "target")
    with pytest.raises(UnsafePathError, match="it is a link"):
        await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    assert list(dest.iterdir()) == []


async def test_egress_refuses_link_at_already_shipped_name(
    staging: Path, dest: Path, outside: Path
) -> None:
    """A link swapped in at a name the manifest lists as shipped is still refused."""
    _write(staging / "restic" / "host" / "keys" / "k1")
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    (staging / "restic" / "host" / "keys" / "k1").unlink()
    _symlink(staging / "restic" / "host" / "keys" / "k1", outside / "target")
    with pytest.raises(UnsafePathError, match="it is a link"):
        await host_egress(staging_dir=str(staging), destination_dir=str(dest))


async def test_egress_refuses_link_at_staged_directory(
    staging: Path, dest: Path, outside: Path
) -> None:
    _write(staging / "restic" / "host" / "config")
    _symlink(staging / "restic" / "host" / "data", outside)
    with pytest.raises(UnsafePathError, match="it is a link"):
        await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    assert list(dest.iterdir()) == []


async def test_egress_refuses_linked_staging_dir(
    tmp_path: Path, dest: Path, outside: Path
) -> None:
    _symlink(tmp_path / "linked", outside)
    with pytest.raises(UnsafePathError, match="it is a link"):
        await host_egress(
            staging_dir=str(tmp_path / "linked"), destination_dir=str(dest)
        )
    assert list(dest.iterdir()) == []


async def test_egress_refuses_link_at_manifest(
    staging: Path, dest: Path, outside: Path
) -> None:
    _write(staging / "restic" / "host" / "config")
    _symlink(staging / MANIFEST_FILENAME, outside / "target")
    with pytest.raises(UnsafePathError, match="it is a link"):
        await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    assert (outside / "target").read_text() == "outside"


async def test_egress_manifest_write_ignores_link_at_old_temp_name(
    staging: Path, dest: Path, outside: Path
) -> None:
    """The manifest goes through an unpredictable temp file, not ``<name>.tmp``."""
    _write(staging / "restic" / "host" / "config")
    _symlink(staging / f"{MANIFEST_FILENAME}.tmp", outside / "target")
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    assert (outside / "target").read_text() == "outside"
    manifest = staging / MANIFEST_FILENAME
    assert not manifest.is_symlink()
    assert manifest.read_text() == "restic/host/config\n"
    assert not [p for p in staging.iterdir() if is_temp_name(p.name)]


async def test_egress_does_not_ship_temp_files(staging: Path, dest: Path) -> None:
    """A temp file a hard kill left beside the manifest is never shipped."""
    _write(staging / "restic" / "host" / "config")
    _write(staging / temp_name(), "partial manifest")
    await host_egress(staging_dir=str(staging), destination_dir=str(dest))
    assert sorted(p.name for p in dest.iterdir()) == ["restic"]


async def test_egress_ships_nested_names_excluded_at_top_level(
    staging: Path, dest: Path
) -> None:
    """Only top-level entries are excluded; the same names deeper are shipped."""
    nested = [
        "restic/context/payload",
        f"restic/{MANIFEST_FILENAME}",
        f"restic/{temp_name()}",
    ]
    for rel in nested:
        _write(staging / rel, rel)

    await host_egress(staging_dir=str(staging), destination_dir=str(dest))

    for rel in nested:
        assert (dest / rel).read_text() == rel
    manifest = set((staging / MANIFEST_FILENAME).read_text().splitlines())
    assert manifest == set(nested)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
async def test_egress_refuses_non_regular_file(staging: Path, dest: Path) -> None:
    (staging / "restic").mkdir()
    os.mkfifo(staging / "restic" / "fifo")
    with pytest.raises(UnsafePathError, match="not a regular file"):
        await host_egress(staging_dir=str(staging), destination_dir=str(dest))


def test_seed_manifest_refuses_link_at_checkpoint_file(
    tmp_path: Path, outside: Path
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    (outside / "ckpt.json").write_text(_checkpoint_json(1))
    _symlink(staging / "ckpt-00001.json", outside / "ckpt.json")
    with pytest.raises(UnsafePathError, match="it is a link"):
        seed_manifest(str(staging), ["ckpt-00001.json"])
    assert not (staging / MANIFEST_FILENAME).exists()
