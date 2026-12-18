"""Tests for the sample checkpoints dir, restic-config.json, and checkpoint file writes."""

from __future__ import annotations

import importlib
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from test_helpers.checkpoint import foreign_owner

from inspect_ai._util.asyncfiles import get_async_filesystem
from inspect_ai._util.nofollow import UnsafePathError
from inspect_ai.util._checkpoint._layout import eval_checkpoints_dir
from inspect_ai.util._checkpoint._layout import staging_dir as staging_dir_module
from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    _read_restic_config,
    checkpoint_file_id,
    delete_eval_checkpoints_dir,
    delete_sample_checkpoints_dir,
    ensure_restic_config,
    ensure_sample_checkpoints_dir,
    sample_checkpoints_dir,
    scan_committed_checkpoints,
    scan_latest_committed_checkpoint,
    write_checkpoint_file,
)
from inspect_ai.util._checkpoint._layout.schemas import (
    Checkpoint,
    ResticConfig,
    SnapshotDetails,
)
from inspect_ai.util._checkpoint._triggers import CheckpointTriggerKind
from inspect_ai.util._checkpoint.resume import resolve_resume_checkpoint


@pytest.fixture(autouse=True)
def _staging_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep the staging dirs that sample deletion clears in a test-owned cache."""
    root = tmp_path_factory.mktemp("staging-cache")

    def cache_dir(subdir: str | None, create: bool = True) -> Path:
        d = root / (subdir or "")
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(staging_dir_module, "inspect_cache_dir", cache_dir)


def _info(
    snapshot_id: str, size_bytes: int = 0, duration_ms: int = 0
) -> SnapshotDetails:
    return SnapshotDetails(
        snapshot_id=snapshot_id, size_bytes=size_bytes, duration_ms=duration_ms
    )


def _checkpoint(
    *,
    checkpoint_id: int,
    trigger: CheckpointTriggerKind,
    turn: int,
    host: SnapshotDetails,
    sandboxes: dict[str, SnapshotDetails] | None = None,
    duration_ms: int = 0,
) -> Checkpoint:
    sb = sandboxes or {}
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        trigger=trigger,
        turn=turn,
        created_at=datetime.now(timezone.utc),
        duration_ms=duration_ms,
        size_bytes=host.size_bytes + sum(s.size_bytes for s in sb.values()),
        host=host,
        sandboxes=sb,
    )


def test_sample_checkpoints_dir_uses_sample_id_and_epoch() -> None:
    assert (
        sample_checkpoints_dir("/logs/foo.checkpoints", "sample-7", 0)
        == "/logs/foo.checkpoints/sample-7__0"
    )


def test_sample_checkpoints_dir_accepts_int_sample_id() -> None:
    assert (
        sample_checkpoints_dir("/logs/foo.checkpoints", 42, 1)
        == "/logs/foo.checkpoints/42__1"
    )


async def test_ensure_creates_dir_and_returns_path(tmp_path: Path) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    assert Path(sample_dir).is_dir()
    assert sample_dir == f"{eval_dir}/s1__0"


async def test_ensure_is_idempotent(tmp_path: Path) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    a = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    b = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    assert a == b
    assert Path(a).is_dir()


async def test_ensure_creates_parent_eval_dir(tmp_path: Path) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    assert Path(eval_dir).is_dir()


async def test_ensure_restic_config_mints_password_on_first_call(
    tmp_path: Path,
) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    sample = await ensure_restic_config(sample_dir)
    assert sample.restic_password
    assert (Path(sample_dir) / "restic" / "restic-config.json").is_file()


async def test_ensure_restic_config_preserves_password_on_second_call(
    tmp_path: Path,
) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    first = await ensure_restic_config(sample_dir)
    second = await ensure_restic_config(sample_dir)
    assert first.restic_password == second.restic_password


async def test_ensure_restic_config_different_samples_get_distinct_passwords(
    tmp_path: Path,
) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    a_dir = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    b_dir = await ensure_sample_checkpoints_dir(eval_dir, "s2", 0)
    a = await ensure_restic_config(a_dir)
    b = await ensure_restic_config(b_dir)
    assert a.restic_password != b.restic_password


async def test_read_restic_config_returns_written_value(tmp_path: Path) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    written = await ensure_restic_config(sample_dir)
    read = await _read_restic_config(sample_dir)
    assert read.restic_password == written.restic_password


async def test_restic_config_round_trip_pydantic(tmp_path: Path) -> None:
    eval_dir = str(tmp_path / "foo.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s1", 0)
    await ensure_restic_config(sample_dir)
    raw = (Path(sample_dir) / "restic" / "restic-config.json").read_text()
    parsed = ResticConfig.model_validate_json(raw)
    assert parsed.restic_password


async def test_write_checkpoint_file_returns_zero_padded_path(tmp_path: Path) -> None:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s1", 0
    )
    path = await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1,
            trigger="turn",
            turn=3,
            host=_info("snap-1"),
        ),
    )
    assert path == f"{sample_dir}/ckpt-00001.json"
    assert Path(path).is_file()


async def test_checkpoint_file_contents_round_trip(tmp_path: Path) -> None:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s", 0
    )
    path = await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=42,
            trigger="manual",
            turn=7,
            host=_info("snap-42", size_bytes=1000, duration_ms=10),
            sandboxes={"default": _info("sb-42", size_bytes=234, duration_ms=20)},
            duration_ms=99,
        ),
    )
    checkpoint = Checkpoint.model_validate_json(Path(path).read_text())
    assert checkpoint.checkpoint_id == 42
    assert checkpoint.trigger == "manual"
    assert checkpoint.turn == 7
    assert checkpoint.host.snapshot_id == "snap-42"
    assert checkpoint.host.duration_ms == 10
    assert checkpoint.sandboxes["default"].snapshot_id == "sb-42"
    assert checkpoint.size_bytes == 1234  # rolled-up total
    assert checkpoint.duration_ms == 99  # whole-cycle


async def test_checkpoint_file_filename_zero_padded_for_lexical_sort(
    tmp_path: Path,
) -> None:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s", 0
    )
    paths = [
        await write_checkpoint_file(
            sample_checkpoints_dir=sample_dir,
            checkpoint=_checkpoint(
                checkpoint_id=cid,
                trigger="turn",
                turn=cid,
                host=_info(f"snap-{cid}"),
            ),
        )
        for cid in (1, 2, 10, 100)
    ]
    names = [Path(p).name for p in paths]
    assert names == sorted(names)
    assert names == [
        "ckpt-00001.json",
        "ckpt-00002.json",
        "ckpt-00010.json",
        "ckpt-00100.json",
    ]


async def test_checkpoint_file_is_pretty_printed_json(tmp_path: Path) -> None:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s", 0
    )
    path = await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1,
            trigger="turn",
            turn=1,
            host=_info("snap-1"),
        ),
    )
    raw = Path(path).read_text()
    assert json.loads(raw)["checkpoint_id"] == 1
    assert "\n" in raw


async def test_scan_latest_committed_checkpoint_returns_latest_parseable(
    tmp_path: Path,
) -> None:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s", 0
    )
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1,
            trigger="turn",
            turn=1,
            host=_info("snap-1"),
        ),
    )
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=2,
            trigger="agent_complete",
            turn=2,
            host=_info("snap-2"),
        ),
    )
    (Path(sample_dir) / "ckpt-00003.json").write_text("{")

    checkpoint = await scan_latest_committed_checkpoint(sample_dir)

    assert checkpoint is not None
    assert checkpoint.checkpoint_id == 2
    assert checkpoint.trigger == "agent_complete"


async def test_scan_committed_checkpoints_skips_torn_files_in_order(
    tmp_path: Path,
) -> None:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s", 0
    )
    for checkpoint_id in (3, 1):
        await write_checkpoint_file(
            sample_checkpoints_dir=sample_dir,
            checkpoint=_checkpoint(
                checkpoint_id=checkpoint_id,
                trigger="turn",
                turn=checkpoint_id,
                host=_info(f"snap-{checkpoint_id}"),
            ),
        )
    (Path(sample_dir) / "ckpt-00002.json").write_text("{")
    (Path(sample_dir) / "ckpt-00004.json").write_text("{")

    committed = await scan_committed_checkpoints(sample_dir)

    assert [c.checkpoint_id for c in committed] == [1, 3]
    latest = await scan_latest_committed_checkpoint(sample_dir)
    assert latest is not None and latest.checkpoint_id == committed[-1].checkpoint_id
    assert await scan_committed_checkpoints(str(tmp_path / "missing")) == []


@pytest.mark.parametrize("error_type", [OSError, FileNotFoundError])
async def test_scan_committed_checkpoints_propagates_read_errors(
    tmp_path: Path,
    error_type: type[OSError],
) -> None:
    """An unreadable (not unparseable) file fails the scan instead of vanishing.

    The list drives orphan discard on resume, which deletes every snapshot
    not in it, so a transient remote read failure must not read as "this
    checkpoint was never committed".
    """
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "foo.checkpoints"), "s", 0
    )
    for checkpoint_id in (1, 2, 3):
        await write_checkpoint_file(
            sample_checkpoints_dir=sample_dir,
            checkpoint=_checkpoint(
                checkpoint_id=checkpoint_id,
                trigger="turn",
                turn=checkpoint_id,
                host=_info(f"snap-{checkpoint_id}"),
            ),
        )
    real_fs = get_async_filesystem()

    class _FlakyFs:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_fs, name)

        async def read_file(self, filename: str) -> bytes:
            if filename.endswith("ckpt-00003.json"):
                raise error_type("checkpoint read failed")
            return await real_fs.read_file(filename)

    # Resolve the submodule explicitly: the `_layout` package re-exports a
    # *function* named `sample_checkpoints_dir`, so a dotted `patch` target
    # (or `from _layout import sample_checkpoints_dir`) lands on that
    # function instead of the module on Python 3.10.
    module = importlib.import_module(
        "inspect_ai.util._checkpoint._layout.sample_checkpoints_dir"
    )
    with patch.object(
        module,
        "get_async_filesystem",
        return_value=_FlakyFs(),
    ):
        with pytest.raises(error_type, match="checkpoint read failed"):
            await scan_committed_checkpoints(sample_dir)
        if error_type is FileNotFoundError:
            latest = await scan_latest_committed_checkpoint(sample_dir)
            assert latest is not None and latest.checkpoint_id == 2
        else:
            # A transport failure must not make an existing checkpoint vanish.
            with pytest.raises(error_type, match="checkpoint read failed"):
                await scan_latest_committed_checkpoint(sample_dir)


# -- resume resolution ---------------------------------------------------
#
# Detection looks only in a sample's own dir: the retry startup copy
# replicated every sample dir from the retried attempt (whose log's
# existence proves the copy completed), so a sample either has a
# committed checkpoint here or runs fresh.


async def _dir_with_checkpoint(root: Path, name: str) -> str:
    sample_dir = await ensure_sample_checkpoints_dir(
        str(root / f"{name}.checkpoints"), "s", 0
    )
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    return sample_dir


async def test_scan_committed_checkpoint(tmp_path: Path) -> None:
    """A dir with a committed checkpoint scans to that checkpoint."""
    sample_dir = await _dir_with_checkpoint(tmp_path, "a")

    checkpoint = await scan_latest_committed_checkpoint(sample_dir)

    assert checkpoint is not None
    assert checkpoint.checkpoint_id == 1


async def test_scan_none_when_nothing_committed(tmp_path: Path) -> None:
    """No committed checkpoint (empty or missing dir) → None (run fresh)."""
    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "a.checkpoints"), "s", 0
    )
    assert await scan_latest_committed_checkpoint(sample_dir) is None
    # missing dir behaves the same as an empty one
    assert await scan_latest_committed_checkpoint(str(tmp_path / "missing")) is None


def test_checkpoint_file_id() -> None:
    assert checkpoint_file_id("ckpt-00007.json") == 7
    assert checkpoint_file_id("ckpt-123456.json") == 123456
    assert checkpoint_file_id("ckpt-foo.json") is None
    assert checkpoint_file_id("ckpt-1_0.json") is None
    assert checkpoint_file_id("ckpt-00007.tar.zst") is None
    assert checkpoint_file_id("ckpt-00007.json.tmp") is None
    assert checkpoint_file_id("restic-config.json") is None


@pytest.mark.parametrize(
    "name",
    [
        "ckpt-1.json",  # int-parses, but not the zero-padded form the writer emits
        "ckpt-000001.json",  # a second name for id 1
        "ckpt-00007.json\n",  # `$` would accept a trailing newline
        "ckpt-\u0663\u0663\u0663\u0663\u0663.json",  # non-ASCII digits: `\\d` accepts them
        "ckpt- 0005.json",
        "xckpt-00007.json",
    ],
)
def test_checkpoint_file_id_accepts_only_the_written_form(name: str) -> None:
    """One name per id: the file a listing offers must round-trip through the writer."""
    assert checkpoint_file_id(name) is None


@pytest.mark.parametrize("sample_id", ["../../escape", "a/b", "/abs", "..", ""])
def test_sample_checkpoints_dir_contains_hostile_sample_id(sample_id: str) -> None:
    """A dataset id with `/` or `..` cannot relocate the per-sample tree."""
    eval_dir = "/logs/foo.checkpoints"
    sample_dir = sample_checkpoints_dir(eval_dir, sample_id, 0)
    assert sample_dir.startswith(f"{eval_dir}/")
    segment = sample_dir.removeprefix(f"{eval_dir}/")
    assert segment == f"{sample_dir_segment(sample_id)}__0"
    assert "/" not in segment
    assert segment.split("__")[0] not in (".", "..")


async def test_ensure_with_hostile_sample_id_creates_dir_inside_eval_dir(
    tmp_path: Path,
) -> None:
    eval_dir = tmp_path / "foo.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "../../x", 0))
    assert sample_dir.is_dir()
    assert sample_dir.parent == eval_dir
    assert not (tmp_path / "x__0").exists()
    assert not (tmp_path.parent / "x__0").exists()


async def test_hostile_sample_id_write_and_resume_lookup_agree(tmp_path: Path) -> None:
    """The write path and the resume lookup derive the same dir name."""
    eval_dir = str(tmp_path / "foo.checkpoints")
    sample_id = "task/variant-3"
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, sample_id, 1)
    lookup_dir = sample_checkpoints_dir(eval_dir, sample_id, 1)
    assert lookup_dir == sample_dir
    assert await scan_latest_committed_checkpoint(lookup_dir) is None
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    checkpoint = await scan_latest_committed_checkpoint(lookup_dir)
    assert checkpoint is not None and checkpoint.checkpoint_id == 1


async def test_delete_sample_checkpoints_dir(tmp_path: Path) -> None:
    """Removes the whole dir (invalidated sample); missing dir is a no-op."""
    eval_dir = str(tmp_path / "a.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s", 0)
    (Path(sample_dir) / "restic" / "host").mkdir(parents=True)
    (Path(sample_dir) / "restic" / "host" / "config").write_text("cfg")
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )

    log_location = str(tmp_path / "a.eval")
    await delete_sample_checkpoints_dir(eval_dir, "s", 0, log_location=log_location)

    assert not Path(sample_dir).exists()
    await delete_sample_checkpoints_dir(  # idempotent
        eval_dir, "s", 0, log_location=log_location
    )


async def test_delete_eval_checkpoints_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removes every sample dir, checkpoint files first; missing dir is a no-op."""
    module = importlib.import_module(
        "inspect_ai.util._checkpoint._layout.sample_checkpoints_dir"
    )
    eval_dir = str(tmp_path / "a.checkpoints")
    for sample_id in ("s1", "s2"):
        sample_dir = await ensure_sample_checkpoints_dir(eval_dir, sample_id, 1)
        (Path(sample_dir) / "restic" / "host").mkdir(parents=True)
        (Path(sample_dir) / "restic" / "host" / "config").write_text("cfg")
        await write_checkpoint_file(
            sample_checkpoints_dir=sample_dir,
            checkpoint=_checkpoint(
                checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
            ),
        )
    sibling_log = tmp_path / "a.eval"
    sibling_log.write_text("log")

    remaining_at_rmtree: list[str] = []
    rmtree = module.shutil.rmtree

    def recording_rmtree(path: Path) -> None:
        remaining_at_rmtree.extend(
            p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file()
        )
        rmtree(path)

    monkeypatch.setattr(module.shutil, "rmtree", recording_rmtree)
    await delete_eval_checkpoints_dir(eval_dir)

    assert not Path(eval_dir).exists()
    assert sibling_log.exists()
    # checkpoint files were gone before the rest of the tree
    assert sorted(remaining_at_rmtree) == [
        "s1__1/restic/host/config",
        "s2__1/restic/host/config",
    ]
    await delete_eval_checkpoints_dir(eval_dir)  # idempotent


async def test_scan_torn_only_checkpoint_file_is_uncommitted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A dir whose only checkpoint file is torn holds nothing committed.

    The sample runs fresh rather than resuming from an unindexed
    snapshot, and the situation is logged since it should not pass
    silently.
    """
    import importlib

    # the package re-exports a function of the same name, which shadows the
    # submodule attribute; resolve the module itself
    module = importlib.import_module(
        "inspect_ai.util._checkpoint._layout.sample_checkpoints_dir"
    )

    sample_dir = await ensure_sample_checkpoints_dir(
        str(tmp_path / "a.checkpoints"), "s", 0
    )
    (Path(sample_dir) / "ckpt-00001.json").write_text('{"checkpoint_id": 1, "torn')
    module.logger.addHandler(caplog.handler)
    try:
        assert await scan_latest_committed_checkpoint(sample_dir) is None
    finally:
        module.logger.removeHandler(caplog.handler)
    assert any("none parse" in r.getMessage() for r in caplog.records)


# -- links and pre-existing directories ----------------------------------


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")


_SAMPLE_CHECKPOINTS_DIR = importlib.import_module(
    "inspect_ai.util._checkpoint._layout.sample_checkpoints_dir"
)


def _tree(root: Path) -> dict[str, bytes | None]:
    """Every path under ``root`` with a regular file's bytes (``None`` otherwise)."""
    return {
        p.relative_to(root).as_posix(): (
            p.read_bytes() if p.is_file() and not p.is_symlink() else None
        )
        for p in root.rglob("*")
    }


@pytest.mark.parametrize("level", ["eval", "sample"])
@pytest.mark.parametrize(
    "existing", ["link", "dangling", "loop", "file", "other_owner"]
)
async def test_ensure_refuses_unsafe_existing_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    existing: str,
) -> None:
    """An existing eval or sample dir must be a directory of this user, not a link.

    A dangling or looping link is refused like any other, before any dir is
    created.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    eval_dir = tmp_path / "a.checkpoints"
    if level == "sample":
        eval_dir.mkdir()
    target = eval_dir if level == "eval" else eval_dir / "s__0"
    match = "it is a link"
    if existing == "link":
        _symlink(target, outside)
    elif existing == "dangling":
        _symlink(target, outside / "missing")
    elif existing == "loop":
        _symlink(target, target)
    elif existing == "file":
        target.write_text("")
        match = "not a directory"
    else:
        if os.name != "posix":
            pytest.skip("owners are checked on POSIX")
        target.mkdir()
        foreign_owner(monkeypatch, _SAMPLE_CHECKPOINTS_DIR, target)
        match = "owned by another user"

    with pytest.raises(UnsafePathError, match=match) as excinfo:
        await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0)
    assert str(target) in str(excinfo.value)
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="owners are checked on POSIX")
async def test_ensure_checks_the_owner_only_of_existing_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dirs that provisioning creates are used whatever owner they report.

    Every dir here reports another owner, as on storage with mapped
    ownership; none existed before, so none is refused.
    """
    eval_dir = tmp_path / "a.checkpoints"
    monkeypatch.setattr(os, "geteuid", lambda: tmp_path.stat().st_uid + 1)

    sample_dir = await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0)

    assert Path(sample_dir) == eval_dir / "s__0"
    assert Path(sample_dir).is_dir()


async def test_escaped_file_uri_log_dir_is_checked_where_it_is_provisioned(
    tmp_path: Path,
) -> None:
    """With a percent-escaped ``file://`` log, the dir checked is the dir made.

    The log dir is decoded once, so a link at the decoded eval dir is refused
    before any dir is made, and no escaped dir appears.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    logs = tmp_path / "logs a"
    logs.mkdir()
    _symlink(logs / "x.checkpoints", outside)
    eval_dir = eval_checkpoints_dir((logs / "x.eval").as_uri(), None)
    assert Path(eval_dir) == logs / "x.checkpoints"

    with pytest.raises(UnsafePathError, match="it is a link"):
        await ensure_sample_checkpoints_dir(eval_dir, "s", 0)
    assert list(outside.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["logs a", "outside"]


async def test_ensure_adopts_existing_dirs(tmp_path: Path) -> None:
    """Existing eval and sample dirs of this user are used as they are."""
    eval_dir = tmp_path / "a.checkpoints"
    (eval_dir / "s__0").mkdir(parents=True)
    (eval_dir / "s__0" / "keep").write_text("keep")

    sample_dir = await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0)

    assert Path(sample_dir) == eval_dir / "s__0"
    assert (eval_dir / "s__0" / "keep").read_text() == "keep"


async def test_ensure_after_delete_recreates_sample_dir(tmp_path: Path) -> None:
    """A sample re-run from scratch in the same attempt gets a new dir."""
    eval_dir = str(tmp_path / "a.checkpoints")
    sample_dir = await ensure_sample_checkpoints_dir(eval_dir, "s", 0)
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    await delete_sample_checkpoints_dir(
        eval_dir, "s", 0, log_location=str(tmp_path / "a.eval")
    )

    assert await ensure_sample_checkpoints_dir(eval_dir, "s", 0) == sample_dir
    assert list(Path(sample_dir).iterdir()) == []


@pytest.mark.parametrize(
    "linked",
    [
        "eval",
        "sample",
        "restic",
        "checkpoint",
        "config",
        "pin",
        "context",
        "special",
        "eval_file",
        "sample_file",
        "eval_dangling",
        "eval_loop",
        "sample_dangling",
        "sample_loop",
    ],
)
async def test_resume_lookup_refuses_link(tmp_path: Path, linked: str) -> None:
    """The lookup checks the sample tree, and the dirs above it, for links.

    That includes the restic config, the strategy pin and ``context/``, which
    the lookup itself does not read, a special file, a file where a dir
    belongs, and a dangling or looping link at the eval or sample dir (an
    ``UnsafePathError``, which a requeue rejects). No checkpoint metadata is
    read before the refusal.
    """
    outside = tmp_path / "outside"
    (outside / "s__0" / "restic").mkdir(parents=True)
    (outside / "s__0" / "ckpt-00001.json").write_text(
        _checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ).model_dump_json()
    )
    before = _tree(outside)
    eval_dir = tmp_path / "a.checkpoints"
    if linked == "eval":
        _symlink(eval_dir, outside)
    elif linked == "eval_dangling":
        _symlink(eval_dir, outside / "missing")
    elif linked == "eval_loop":
        _symlink(eval_dir, eval_dir)
    elif linked == "eval_file":
        eval_dir.write_text("not a dir")
    else:
        eval_dir.mkdir()
        if linked == "sample":
            _symlink(eval_dir / "s__0", outside / "s__0")
        elif linked == "sample_dangling":
            _symlink(eval_dir / "s__0", outside / "missing")
        elif linked == "sample_loop":
            _symlink(eval_dir / "s__0", eval_dir / "s__0")
        elif linked == "sample_file":
            (eval_dir / "s__0").write_text("not a dir")
        elif linked == "context":
            (eval_dir / "s__0" / "context").mkdir(parents=True)
            _symlink(
                eval_dir / "s__0" / "context" / "events.json",
                outside / "s__0" / "ckpt-00001.json",
            )
        elif linked in ("restic", "checkpoint"):
            (eval_dir / "s__0").mkdir()
            rel = "restic" if linked == "restic" else "ckpt-00001.json"
            _symlink(eval_dir / "s__0" / rel, outside / "s__0" / rel)
        else:
            (eval_dir / "s__0" / "restic").mkdir(parents=True)
            if linked == "special":
                if not hasattr(os, "mkfifo"):
                    pytest.skip("no FIFOs here")
                os.mkfifo(eval_dir / "s__0" / "restic" / "pipe")
            else:
                name = (
                    "restic-config.json"
                    if linked == "config"
                    else "snapshot-strategies.json"
                )
                _symlink(
                    eval_dir / "s__0" / "restic" / name,
                    outside / "s__0" / "ckpt-00001.json",
                )

    match = {
        "special": "not a regular file or directory",
        "eval_file": "not a directory",
        "sample_file": "not a directory",
    }.get(linked, "it is a link")
    with (
        patch(
            "inspect_ai.util._checkpoint.resume.scan_latest_committed_checkpoint"
        ) as scan,
        pytest.raises(UnsafePathError, match=match),
    ):
        await resolve_resume_checkpoint(str(eval_dir), "s", 0)
    scan.assert_not_called()
    assert _tree(outside) == before


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="POSIX modes, not as root"
)
async def test_resume_lookup_propagates_unreadable_dir(tmp_path: Path) -> None:
    """A directory the scan cannot list fails the lookup (a requeue rejects it)."""
    eval_dir = tmp_path / "a.checkpoints"
    restic = eval_dir / "s__0" / "restic"
    restic.mkdir(parents=True)
    restic.chmod(0)
    try:
        with pytest.raises(PermissionError):
            await resolve_resume_checkpoint(str(eval_dir), "s", 0)
    finally:
        restic.chmod(0o700)


async def test_delete_sample_checkpoints_dir_refuses_link(tmp_path: Path) -> None:
    eval_dir = tmp_path / "a.checkpoints"
    await ensure_sample_checkpoints_dir(str(eval_dir), "other", 0)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ckpt-00001.json").write_text("{}")
    _symlink(eval_dir / "s__0", outside)

    with pytest.raises(UnsafePathError, match="Refusing to delete"):
        await delete_sample_checkpoints_dir(
            str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
        )
    assert (outside / "ckpt-00001.json").exists()


async def test_delete_sample_checkpoints_dir_refuses_file_at_sample_dir(
    tmp_path: Path,
) -> None:
    eval_dir = tmp_path / "a.checkpoints"
    eval_dir.mkdir()
    (eval_dir / "s__0").write_text("keep")

    with pytest.raises(UnsafePathError, match="Refusing to delete"):
        await delete_sample_checkpoints_dir(
            str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
        )
    assert (eval_dir / "s__0").read_text() == "keep"


@pytest.mark.parametrize("parent", ["link", "file"])
async def test_delete_sample_checkpoints_dir_refuses_linked_eval_dir(
    tmp_path: Path, parent: str
) -> None:
    outside = tmp_path / "outside"
    (outside / "s__0").mkdir(parents=True)
    (outside / "s__0" / "ckpt-00001.json").write_text("{}")
    eval_dir = tmp_path / "a.checkpoints"
    if parent == "link":
        _symlink(eval_dir, outside)
    else:
        eval_dir.write_text("keep")

    with pytest.raises(
        UnsafePathError, match=f"Refusing to delete .*{re.escape(str(eval_dir))}"
    ):
        await delete_sample_checkpoints_dir(
            str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
        )
    with pytest.raises(UnsafePathError, match="Refusing to delete"):
        await delete_eval_checkpoints_dir(str(eval_dir))
    assert (outside / "s__0" / "ckpt-00001.json").exists()
    assert parent == "link" or eval_dir.read_text() == "keep"


async def test_delete_removes_inner_links_not_their_targets(tmp_path: Path) -> None:
    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ckpt-00001.json").write_text("{}")
    _symlink(sample_dir / "ckpt-00001.json", outside / "ckpt-00001.json")
    _symlink(sample_dir / "restic", outside)

    await delete_sample_checkpoints_dir(
        str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
    )

    assert not sample_dir.exists()
    assert (outside / "ckpt-00001.json").read_text() == "{}"


@pytest.mark.parametrize("root", ["link", "file"])
async def test_delete_eval_checkpoints_dir_refuses_unsafe_root(
    tmp_path: Path, root: str
) -> None:
    """Eval retention refuses a link or non-directory at the eval checkpoints dir."""
    outside = tmp_path / "outside"
    (outside / "s__0").mkdir(parents=True)
    (outside / "s__0" / "ckpt-00001.json").write_text("{}")
    eval_dir = tmp_path / "a.checkpoints"
    if root == "link":
        _symlink(eval_dir, outside)
    else:
        eval_dir.write_text("keep")

    with pytest.raises(UnsafePathError, match="Refusing to delete"):
        await delete_eval_checkpoints_dir(str(eval_dir))
    assert (outside / "s__0" / "ckpt-00001.json").read_text() == "{}"
    assert root == "link" or eval_dir.read_text() == "keep"


@pytest.mark.parametrize("entry", ["sample", "eval"])
async def test_delete_does_not_descend_into_directory_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """The checkpoint-first pass skips a directory link, as a Windows junction.

    A junction is a directory to ``Path.rglob`` before Python 3.12, so the
    stand-in is a real directory that ``is_link`` reports as a link. It is
    matched by inode, which ``DirEntry.stat()`` can leave zero on Windows,
    where ``test_delete_removes_junction_not_its_target`` runs instead.
    """
    if os.name != "posix":
        pytest.skip("the stand-in is matched by inode")
    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    await write_checkpoint_file(
        sample_checkpoints_dir=str(sample_dir),
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    # inside the sample dir, or at a sample slot of the eval dir
    junction = (
        sample_dir / "restic" / "junction" if entry == "sample" else eval_dir / "j__0"
    )
    junction.mkdir(parents=True)
    (junction / "ckpt-00002.json").write_text("{}")
    junction_id = (junction.stat().st_dev, junction.stat().st_ino)
    module = _SAMPLE_CHECKPOINTS_DIR
    is_link = module.is_link
    monkeypatch.setattr(
        module,
        "is_link",
        lambda st: (st.st_dev, st.st_ino) == junction_id or is_link(st),
    )
    left_at_rmtree: list[str] = []
    rmtree = module.shutil.rmtree

    def recording_rmtree(path: Path) -> None:
        left_at_rmtree.extend(
            p.relative_to(path).as_posix() for p in path.rglob("ckpt-*.json")
        )
        rmtree(path)

    monkeypatch.setattr(module.shutil, "rmtree", recording_rmtree)

    if entry == "sample":
        await delete_sample_checkpoints_dir(
            str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
        )
        expected = "restic/junction/ckpt-00002.json"
    else:
        await delete_eval_checkpoints_dir(str(eval_dir))
        expected = "j__0/ckpt-00002.json"

    assert left_at_rmtree == [expected]
    assert not sample_dir.exists()


@pytest.mark.parametrize("level", ["sample", "eval"])
async def test_delete_unlinks_checkpoint_files_newest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    """Checkpoint files in each sample dir go newest first, then the tree.

    A link with a checkpoint file's name is left for the tree removal.
    """
    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    other_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "t", 0))
    for path in (
        sample_dir / "ckpt-00001.json",
        sample_dir / "ckpt-00003.json",
        sample_dir / "restic" / "ckpt-00009.json",
        other_dir / "ckpt-00002.json",
        eval_dir / "ckpt-00007.json",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    try:
        (sample_dir / "ckpt-00005.json").symlink_to(outside)
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")
    events: list[str] = []
    unlink = Path.unlink

    def recording_unlink(path: Path, missing_ok: bool = False) -> None:
        events.append(path.name)
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", recording_unlink)
    module = _SAMPLE_CHECKPOINTS_DIR
    rmtree = module.shutil.rmtree

    def recording_rmtree(path: Path) -> None:
        events.append("rmtree")
        assert (sample_dir / "ckpt-00005.json").is_symlink()
        # only checkpoint files in sample dirs are commit points
        assert (eval_dir / "ckpt-00007.json").exists()
        rmtree(path)

    monkeypatch.setattr(module.shutil, "rmtree", recording_rmtree)

    if level == "sample":
        await delete_sample_checkpoints_dir(
            str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
        )
        expected = ["ckpt-00003.json", "ckpt-00001.json", "rmtree"]
    else:
        await delete_eval_checkpoints_dir(str(eval_dir))
        expected = ["ckpt-00003.json", "ckpt-00002.json", "ckpt-00001.json", "rmtree"]

    # a checkpoint-named file below a sample dir goes with the tree
    assert events == expected
    assert not sample_dir.exists()
    assert outside.read_text() == "{}"


@pytest.mark.parametrize("scheme", ["file", "local", "file:", "local:"])
async def test_delete_refuses_local_uri_before_deleting(
    tmp_path: Path, scheme: str
) -> None:
    """Deletion takes a plain local path; a local URI is refused before any delete.

    Shortened spellings (``file:/x``, ``local:x``) are refused too.
    """
    eval_dir = tmp_path / "a b.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    (sample_dir / "ckpt-00001.json").write_text("{}")
    log_location = str(tmp_path / "a b.eval")
    staging = Path(staging_dir_module.sample_staging_dir(log_location, "s", 0))
    staging.mkdir(parents=True)
    uri = {
        "file": eval_dir.as_uri(),
        "local": f"local://{eval_dir.as_posix()}",
    }.get(scheme, f"{scheme}{eval_dir.as_posix()}")

    with pytest.raises(ValueError, match="local URI"):
        await delete_sample_checkpoints_dir(uri, "s", 0, log_location=log_location)
    with pytest.raises(ValueError, match="local URI"):
        await delete_eval_checkpoints_dir(uri)
    assert (sample_dir / "ckpt-00001.json").exists()
    assert staging.is_dir()


@pytest.mark.parametrize("step", ["lookup", "provision"])
async def test_lookup_and_provisioning_refuse_local_uri(
    tmp_path: Path, step: str
) -> None:
    """The resume lookup and provisioning take a plain path, not a local URI.

    Nothing is created before the refusal.
    """
    eval_dir = tmp_path / "a b.checkpoints"
    with pytest.raises(ValueError, match="local URI"):
        if step == "lookup":
            await resolve_resume_checkpoint(eval_dir.as_uri(), "s", 0)
        else:
            await ensure_sample_checkpoints_dir(eval_dir.as_uri(), "s", 0)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("log_name", ["x.eval", "..eval"])
async def test_local_delete_leaves_staging_alone(tmp_path: Path, log_name: str) -> None:
    """Deleting a local sample dir neither computes nor clears staging.

    Staging belongs to S3 destinations only, so a log name with no usable
    staging name (``.``) does not stop the delete.
    """
    eval_dir = tmp_path / "x.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    (sample_dir / "ckpt-00001.json").write_text("{}")
    log_location = str(tmp_path / log_name)
    staging = None
    if log_name == "x.eval":
        staging = Path(staging_dir_module.sample_staging_dir(log_location, "s", 0))
        staging.mkdir(parents=True)

    await delete_sample_checkpoints_dir(
        str(eval_dir), "s", 0, log_location=log_location
    )
    assert not sample_dir.exists()
    assert staging is None or staging.is_dir()


@pytest.mark.parametrize("slot", ["in_sample", "sample"])
async def test_delete_removes_junction_not_its_target(
    tmp_path: Path, slot: str
) -> None:
    """A junction inside a sample dir, or at a sample slot, is not followed."""
    if sys.platform != "win32":
        pytest.skip("directory junctions are Windows only")
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ckpt-00001.json").write_text("{}")
    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    if slot == "in_sample":
        _winapi.CreateJunction(str(outside), str(sample_dir / "restic"))
        await delete_sample_checkpoints_dir(
            str(eval_dir), "s", 0, log_location=str(tmp_path / "a.eval")
        )
        assert not sample_dir.exists()
    else:
        _winapi.CreateJunction(str(outside), str(eval_dir / "t__0"))
        with pytest.raises(UnsafePathError, match="Refusing to delete"):
            await delete_sample_checkpoints_dir(
                str(eval_dir), "t", 0, log_location=str(tmp_path / "a.eval")
            )
        await delete_eval_checkpoints_dir(str(eval_dir))
        assert not eval_dir.exists()
    assert (outside / "ckpt-00001.json").read_text() == "{}"


@pytest.mark.parametrize("handles", ["dir_fd", "lstat"])
async def test_resume_lookup_refuses_nested_reparse_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handles: str
) -> None:
    """A directory reported as a reparse point below a sample dir fails the lookup.

    Portable stand-in for a Windows junction: the directory's stat carries
    ``FILE_ATTRIBUTE_REPARSE_POINT``, and the lookup runs through the
    handle-free checks Windows uses (``lstat``) as well as directory handles.
    The stand-in is matched by inode, which ``DirEntry.stat()`` can leave
    zero on Windows, where ``test_resume_lookup_refuses_nested_junction``
    runs instead.
    """
    from types import SimpleNamespace

    from inspect_ai._util import nofollow

    if os.name != "posix":
        pytest.skip("the stand-in is matched by inode")
    monkeypatch.setattr(nofollow, "_DIR_FD", handles == "dir_fd")
    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    marked = sample_dir / "restic" / "host" / "data"
    marked.mkdir(parents=True)
    marked_id = (marked.stat().st_dev, marked.stat().st_ino)
    real_is_link = nofollow.is_link

    def is_link(st: os.stat_result) -> bool:
        if (st.st_dev, st.st_ino) == marked_id:
            st = cast(
                os.stat_result,
                SimpleNamespace(
                    st_mode=st.st_mode,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                ),
            )
        return real_is_link(st)

    monkeypatch.setattr(nofollow, "is_link", is_link)
    with (
        patch(
            "inspect_ai.util._checkpoint.resume.scan_latest_committed_checkpoint"
        ) as scan,
        pytest.raises(UnsafePathError, match="it is a link"),
    ):
        await resolve_resume_checkpoint(str(eval_dir), "s", 0)
    scan.assert_not_called()


async def test_resume_lookup_refuses_nested_junction(tmp_path: Path) -> None:
    """A junction below a sample dir fails the resume lookup before any scan."""
    if sys.platform != "win32":
        pytest.skip("directory junctions are Windows only")
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ckpt-00001.json").write_text("{}")
    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    (sample_dir / "restic" / "host").mkdir(parents=True)
    _winapi.CreateJunction(str(outside), str(sample_dir / "restic" / "host" / "data"))
    with (
        patch(
            "inspect_ai.util._checkpoint.resume.scan_latest_committed_checkpoint"
        ) as scan,
        pytest.raises(UnsafePathError, match="it is a link"),
    ):
        await resolve_resume_checkpoint(str(eval_dir), "s", 0)
    scan.assert_not_called()
    assert (outside / "ckpt-00001.json").read_text() == "{}"


@pytest.mark.parametrize(
    "sample_id",
    [
        "%2e%2e%2fvictim",
        pytest.param(
            "a#b?c",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows file names cannot hold '?'"
            ),
        ),
        "50%",
        "%41",
    ],
)
async def test_file_uri_eval_dir_keeps_sample_id_literal(
    tmp_path: Path, sample_id: str
) -> None:
    """With a ``file://`` log, a sample id is never percent-decoded.

    The log dir is decoded once, and the write, the resume lookup and the
    delete all use the directory named by the id itself.
    """
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "victim__1").mkdir()
    (logs / "victim__1" / "keep").write_text("keep")
    eval_path = logs / "a.checkpoints"
    log_uri = (logs / "a.eval").as_uri()
    eval_uri = eval_checkpoints_dir(log_uri, None)
    assert Path(eval_uri) == eval_path
    literal = eval_path / f"{sample_id}__1"

    sample_dir = await ensure_sample_checkpoints_dir(eval_uri, sample_id, 1)
    assert Path(sample_dir) == literal
    assert Path(sample_checkpoints_dir(eval_uri, sample_id, 1)) == literal
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    assert [p.name for p in eval_path.iterdir()] == [literal.name]
    found = await scan_latest_committed_checkpoint(
        sample_checkpoints_dir(eval_uri, sample_id, 1)
    )
    assert found is not None and found.checkpoint_id == 1
    before = _tree(tmp_path)

    await delete_sample_checkpoints_dir(eval_uri, sample_id, 1, log_location=log_uri)

    assert not literal.exists()
    after = _tree(tmp_path)
    assert {k: v for k, v in before.items() if not k.startswith("logs/a.")} == {
        k: v for k, v in after.items() if not k.startswith("logs/a.")
    }


@pytest.mark.parametrize("vanishes", ["once_removed", "once_kept", "always"])
async def test_resume_lookup_rescans_a_tree_that_changes_during_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vanishes: str
) -> None:
    """A scan interrupted by a vanishing entry starts over; it never passes half done.

    A tree deleted meanwhile (a requeue's fresh re-run) has nothing to resume.
    A tree that keeps changing fails after three scans.
    """
    import shutil

    from inspect_ai._util.nofollow import iter_files as real_iter_files
    from inspect_ai.util._checkpoint import _async_fs

    eval_dir = tmp_path / "a.checkpoints"
    sample_dir = Path(await ensure_sample_checkpoints_dir(str(eval_dir), "s", 0))
    await write_checkpoint_file(
        sample_checkpoints_dir=str(sample_dir),
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    calls: list[str] = []

    def iter_files(root: str, **kwargs: Any) -> Any:
        calls.append(root)
        if vanishes == "always" or len(calls) == 1:
            if vanishes == "once_removed":
                shutil.rmtree(sample_dir)
            raise FileNotFoundError(2, "No such file or directory", root)
        return real_iter_files(root, **kwargs)

    monkeypatch.setattr(_async_fs, "iter_files", iter_files)
    if vanishes == "always":
        with (
            patch(
                "inspect_ai.util._checkpoint.resume.scan_latest_committed_checkpoint"
            ) as scan,
            pytest.raises(FileNotFoundError),
        ):
            await resolve_resume_checkpoint(str(eval_dir), "s", 0)
        assert len(calls) == 3
        scan.assert_not_called()
        return
    found = await resolve_resume_checkpoint(str(eval_dir), "s", 0)
    if vanishes == "once_removed":
        assert found is None and len(calls) == 1
    else:
        assert found is not None and len(calls) == 2


async def test_non_local_location_is_not_checked_as_a_host_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A location on another fsspec filesystem is not read as a host path.

    Its dir is made on that filesystem, and no host path is examined.
    """
    from inspect_ai._util.file import filesystem
    from inspect_ai.util._checkpoint import _async_fs

    def host_scan(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"host path examined: {args}")

    monkeypatch.setattr(_async_fs, "Directory", host_scan)
    monkeypatch.setattr(_async_fs, "iter_files", host_scan)
    location = f"memory://{(tmp_path / 'a.checkpoints').as_posix()}"
    assert eval_checkpoints_dir(f"memory://{tmp_path.as_posix()}/a.eval", None) == (
        location
    )

    _async_fs.check_checkpoint_tree(f"{location}/s__0")
    assert await resolve_resume_checkpoint(location, "s", 0) is None
    sample_dir = await ensure_sample_checkpoints_dir(location, "s", 0)
    assert sample_dir == f"{location}/s__0"
    assert filesystem(sample_dir).exists(sample_dir)
    assert not (tmp_path / "a.checkpoints").exists()


async def test_checkpoints_under_a_linked_log_dir_are_used(tmp_path: Path) -> None:
    """Links above the eval checkpoints dir are followed: copy, lookup and cleanup work."""
    from inspect_ai.util._checkpoint._resume_copy import copy_resume_payloads

    real = tmp_path / "real"
    real.mkdir()
    logs = tmp_path / "logs"
    _symlink(logs, real)
    old_eval = logs / "old.checkpoints"
    sample_dir = await ensure_sample_checkpoints_dir(str(old_eval), "s", 0)
    await write_checkpoint_file(
        sample_checkpoints_dir=sample_dir,
        checkpoint=_checkpoint(
            checkpoint_id=1, trigger="turn", turn=1, host=_info("snap-1")
        ),
    )
    new_eval = logs / "new.checkpoints"

    await copy_resume_payloads(
        source_eval_dir=str(old_eval), destination_eval_dir=str(new_eval)
    )
    assert await resolve_resume_checkpoint(str(new_eval), "s", 0) is not None
    assert (real / "new.checkpoints" / "s__0" / "ckpt-00001.json").is_file()
    await delete_eval_checkpoints_dir(str(new_eval))
    assert not (real / "new.checkpoints").exists()
    assert logs.is_symlink()


def test_remote_checks_create_no_filesystem(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deciding that a path is not local, and so not checked, creates no client."""
    from inspect_ai.util._checkpoint import _async_fs

    def no_filesystem(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a filesystem was created")

    monkeypatch.setattr(_async_fs, "filesystem", no_filesystem)
    for remote in ("s3://bucket/a.checkpoints/s__0", "gs://bucket/a.checkpoints"):
        assert not _async_fs.is_local_path(remote)
        _async_fs.check_adoptable_dir(remote)
        _async_fs.check_checkpoint_tree(remote)
    assert _async_fs.is_local_path("/logs/a.checkpoints")
