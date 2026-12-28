"""Tests for the sample staging dir path computation and creation."""

from __future__ import annotations

import ntpath
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from test_helpers.checkpoint import foreign_owner

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.log_layout import is_single_component
from inspect_ai._util.nofollow import UnsafePathError
from inspect_ai.util._checkpoint import Manual
from inspect_ai.util._checkpoint._layout import staging_dir as staging_dir_module
from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
from inspect_ai.util._checkpoint._layout.staging_dir import (
    _eval_staging_dir,
    clear_sample_staging_dir,
    context_dir,
    ensure_context_dir,
    ensure_sample_staging_dir,
    ensure_storage_dir,
    sample_staging_dir,
)
from inspect_ai.util._checkpoint._snapshot.registry import (
    STRATEGY_ARCHIVE,
    STRATEGY_RESTIC,
    strategy_storage_subpath,
)
from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint
from inspect_ai.util._checkpoint.config import ResolvedCheckpointConfig
from inspect_ai.util._checkpoint.hydrate import hydrate
from inspect_ai.util._checkpoint.sandbox_paths import (
    ResolvedBackupPaths,
    SandboxBackupPaths,
)


@contextmanager
def _patch_cache_dir(tmp_path: Path) -> Iterator[None]:
    """Redirect ``inspect_cache_dir`` to a tmp directory."""

    def fake_cache_dir(subdir: str | None, create: bool = True) -> Path:
        d = tmp_path / (subdir or "")
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    with patch(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        side_effect=fake_cache_dir,
    ):
        yield


@pytest.fixture
def cache_dir(tmp_path: Path) -> Iterator[Path]:
    with _patch_cache_dir(tmp_path):
        yield tmp_path


def test_eval_staging_dir_strips_checkpoints_suffix(cache_dir: Path) -> None:
    assert _eval_staging_dir("/logs/foo.checkpoints") == str(
        cache_dir / "checkpoints/foo-60b5e5a34729"
    )


def test_eval_staging_dir_handles_s3_uri(cache_dir: Path) -> None:
    assert _eval_staging_dir("s3://bucket/path/foo.checkpoints") == str(
        cache_dir / "checkpoints/foo-df6fc2485371"
    )


def test_eval_staging_dir_distinguishes_destinations(cache_dir: Path) -> None:
    # Same basename, different destinations: staging must not collide.
    assert _eval_staging_dir("s3://bucket/foo.checkpoints") != _eval_staging_dir(
        "s3://other/foo.checkpoints"
    )


def test_eval_staging_dir_keyed_by_destination_not_log(cache_dir: Path) -> None:
    # A `checkpoints_location` override moves the destination without
    # moving the log; staging follows the destination. A log and its
    # `-recovered` copy resolve to the same destination and share
    # staging, as before.
    from inspect_ai._util.log_layout import eval_checkpoints_dir

    log = "s3://logs/foo.eval"
    assert _eval_staging_dir(eval_checkpoints_dir(log, "s3://a")) != _eval_staging_dir(
        eval_checkpoints_dir(log, "s3://b")
    )
    assert _eval_staging_dir(
        eval_checkpoints_dir("s3://logs/foo-recovered.eval", None)
    ) == _eval_staging_dir(eval_checkpoints_dir(log, None))


def test_eval_staging_dir_passthrough_when_no_suffix(cache_dir: Path) -> None:
    """Destination basename is kept (minus `.checkpoints`) for recognizability."""
    assert _eval_staging_dir("/logs/raw_name.checkpoints") == str(
        cache_dir / "checkpoints/raw_name-80e511dab613"
    )


def test_sample_staging_dir_uses_sample_id_and_epoch(cache_dir: Path) -> None:
    assert sample_staging_dir("/logs/foo.checkpoints", "s7", 2) == str(
        cache_dir / "checkpoints/foo-60b5e5a34729/s7__2"
    )


async def test_ensure_creates_dir_and_returns_path(cache_dir: Path) -> None:
    sample_dir = await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    assert Path(sample_dir).is_dir()
    assert sample_dir == str(cache_dir / "checkpoints/foo-60b5e5a34729/s1__0")


async def test_hostile_sample_id_stays_inside_eval_staging_dir(cache_dir: Path) -> None:
    """A dataset id with `..` cannot relocate the staging tree."""
    sample_id = "../../escape"
    sample_dir = Path(
        await ensure_sample_staging_dir("/logs/foo.checkpoints", sample_id, 0)
    )
    assert sample_dir.is_dir()
    assert sample_dir.parent == cache_dir / "checkpoints/foo-60b5e5a34729"
    assert sample_dir.name == f"{sample_dir_segment(sample_id)}__0"
    assert not (cache_dir / "escape__0").exists()
    assert sample_staging_dir("/logs/foo.checkpoints", sample_id, 0) == str(sample_dir)


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "outside"
    d.mkdir(mode=0o700)
    (d / "kept").write_text("kept")
    return d


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
async def test_ensure_creates_private_dir(cache_dir: Path) -> None:
    sample_dir = Path(await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    assert stat.S_IMODE(sample_dir.stat().st_mode) == 0o700
    context = Path(await ensure_context_dir(str(sample_dir), private=True))
    assert stat.S_IMODE(context.stat().st_mode) == 0o700


async def test_ensure_refuses_link_at_sample_dir(
    cache_dir: Path, outside: Path
) -> None:
    _symlink(Path(sample_staging_dir("/logs/foo.checkpoints", "s1", 0)), outside)
    with pytest.raises(UnsafePathError, match="it is a link"):
        await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)


@pytest.mark.skipif(os.name != "posix", reason="POSIX owners")
async def test_ensure_refuses_eval_staging_dir_owned_by_another_user(
    cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample_dir = Path(sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    sample_dir.parent.mkdir(parents=True)
    foreign_owner(monkeypatch, staging_dir_module, sample_dir.parent)
    with pytest.raises(UnsafePathError, match="owned by another user"):
        await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    assert not sample_dir.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
async def test_ensure_refuses_sample_dir_open_to_others(cache_dir: Path) -> None:
    sample_dir = Path(sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    sample_dir.mkdir(parents=True, mode=0o755)
    sample_dir.chmod(0o755)
    with pytest.raises(UnsafePathError, match="expected 0700"):
        await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)


@pytest.mark.parametrize("private", [True, False])
async def test_ensure_context_dir_refuses_link(
    tmp_path: Path, outside: Path, private: bool
) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    _symlink(Path(context_dir(str(root))), outside)
    with pytest.raises(UnsafePathError, match="it is a link"):
        await ensure_context_dir(str(root), private=private)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
async def test_ensure_context_dir_mode_checked_only_when_private(
    tmp_path: Path,
) -> None:
    context = Path(context_dir(str(tmp_path)))
    context.mkdir()
    context.chmod(0o755)
    assert await ensure_context_dir(str(tmp_path), private=False) == str(context)
    with pytest.raises(UnsafePathError, match="expected 0700"):
        await ensure_context_dir(str(tmp_path), private=True)


@pytest.mark.parametrize("strategy", [STRATEGY_ARCHIVE, STRATEGY_RESTIC])
async def test_ensure_storage_dir_creates_each_component(
    tmp_path: Path, strategy: str
) -> None:
    subpath = strategy_storage_subpath(strategy, "web")
    await ensure_storage_dir(str(tmp_path), subpath)
    assert (tmp_path / subpath).is_dir()
    await ensure_storage_dir(str(tmp_path), subpath)


@pytest.mark.parametrize("strategy", [STRATEGY_ARCHIVE, STRATEGY_RESTIC])
async def test_ensure_storage_dir_refuses_link_at_any_component(
    tmp_path: Path, outside: Path, strategy: str
) -> None:
    """A link already at e.g. ``sandboxes`` is refused, not created through."""
    subpath = strategy_storage_subpath(strategy, "web")
    parts = Path(subpath).parts
    for depth in range(1, len(parts) + 1):
        root = tmp_path / f"root{depth}"
        link = root.joinpath(*parts[:depth])
        link.parent.mkdir(parents=True, exist_ok=True)
        _symlink(link, outside)
        with pytest.raises(UnsafePathError, match="it is a link"):
            await ensure_storage_dir(str(root), subpath)
        assert sorted(p.name for p in outside.iterdir()) == ["kept"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
async def test_hydrate_refuses_link_at_storage_dir_in_staging(
    cache_dir: Path, outside: Path, mock_s3: None
) -> None:
    """Hydrate refuses a planted storage link before it creates the context dir."""
    log_location = "s3://test-bucket/logs/foo.eval"
    sample_root = Path(
        sample_staging_dir("s3://test-bucket/logs/foo.checkpoints", "s1", 0)
    )
    sample_root.mkdir(parents=True, mode=0o700)
    # restic/sandboxes/default: the link goes below restic/, which also
    # holds the restic config and the strategy pin
    subpath = Path(strategy_storage_subpath(STRATEGY_RESTIC, "default"))
    _symlink(sample_root.joinpath(*subpath.parts[:2]), outside)

    backup_paths = ResolvedBackupPaths(
        paths={"default": SandboxBackupPaths(include=["/root"])}, unscopable={}
    )
    with (
        patch(
            "inspect_ai.util._checkpoint.hydrate.resolve_sandbox_backup_paths",
            return_value=backup_paths,
        ),
        patch(
            "inspect_ai.util._checkpoint.hydrate.resolve_restic",
            return_value=Path("/nonexistent/restic"),
        ),
        pytest.raises(UnsafePathError, match="it is a link"),
    ):
        async with AsyncFilesystem():
            await hydrate(
                config=ResolvedCheckpointConfig(trigger=Manual()),
                log_location=log_location,
                sample_id="s1",
                epoch=0,
                resume_checkpoint=None,
            )

    assert not Path(context_dir(str(sample_root))).exists()
    assert sorted(p.name for p in outside.iterdir()) == ["kept"]


async def test_lookup_and_clear_leave_a_missing_cache_absent(cache_dir: Path) -> None:
    """Computing staging paths and clearing an absent sample create nothing."""
    _eval_staging_dir("/logs/foo.checkpoints")
    sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    await clear_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    assert not (cache_dir / "checkpoints").exists()


@pytest.mark.parametrize("where", ["cache", "log"])
def test_staging_dir_holding_double_colon_is_refused(
    tmp_path: Path, where: str
) -> None:
    """A staging dir holding ``::`` (a chained URL to fsspec) is refused."""
    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    cache = tmp_path / ("a::b" if where == "cache" else "cache")
    eval_dir = (
        "s3://bucket/logs/x::y.checkpoints"
        if where == "log"
        else "s3://bucket/logs/x.checkpoints"
    )
    with _patch_cache_dir(cache), pytest.raises(ValueError, match="holds '::'"):
        sample_staging_dir(eval_dir, "s1", 0)


async def test_clear_removes_sample_dir(cache_dir: Path) -> None:
    sample_dir = Path(await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    (sample_dir / "file").write_text("x")
    await clear_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    assert not sample_dir.exists()
    await clear_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)


async def test_clear_refuses_link_at_sample_dir(cache_dir: Path, outside: Path) -> None:
    sample_dir = Path(sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    _symlink(sample_dir, outside)
    with pytest.raises(UnsafePathError, match="Refusing to clear"):
        await clear_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    assert sample_dir.is_symlink()
    assert (outside / "kept").read_text() == "kept"


@pytest.mark.skipif(os.name != "posix", reason="POSIX owners")
async def test_clear_leaves_staging_under_another_users_eval_staging_dir(
    cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clearing does nothing under an eval staging dir owned by another user.

    Provisioning then refuses that dir, so nothing below it is removed first.
    """
    sample_dir = Path(sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    sample_dir.mkdir(parents=True)
    (sample_dir / "kept").write_text("kept")
    foreign_owner(monkeypatch, staging_dir_module, sample_dir.parent)
    await clear_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    assert (sample_dir / "kept").read_text() == "kept"


@pytest.mark.parametrize("parent", ["link", "file"])
@pytest.mark.parametrize("operation", ["clear", "ensure"])
async def test_staging_does_not_use_link_at_eval_staging_dir(
    cache_dir: Path,
    outside: Path,
    operation: str,
    parent: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is cleared or created through a link or file at the eval staging dir.

    Clearing leaves it alone without looking up the sample dir through it,
    so a sample that uses no staging (a local destination) is not failed by
    it; creating refuses it.
    """
    sample_dir = Path(sample_staging_dir("/logs/foo.checkpoints", "s1", 0))
    sample_dir.parent.parent.mkdir(parents=True, exist_ok=True)
    (outside / "s1__0").mkdir(mode=0o700)
    (outside / "s1__0" / "kept").write_text("kept")
    if parent == "link":
        _symlink(sample_dir.parent, outside)
    else:
        sample_dir.parent.write_text("keep")

    if operation == "clear":
        looked_up: list[Path] = []

        def recording(real: Any) -> Any:
            def lookup(path: Any, *args: Any, **kwargs: Any) -> Any:
                if isinstance(path, (str, os.PathLike)):
                    looked_up.append(Path(path))
                return real(path, *args, **kwargs)

            return lookup

        for name in ("lstat", "stat", "scandir", "listdir"):
            monkeypatch.setattr(os, name, recording(getattr(os, name)))
        await clear_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
        monkeypatch.undo()
        # nothing inside the eval staging dir is looked up, through a link
        # or otherwise
        assert not [p for p in looked_up if sample_dir.parent in p.parents]
    else:
        match = "is a link" if parent == "link" else "not a directory"
        with pytest.raises(UnsafePathError, match=match):
            await ensure_sample_staging_dir("/logs/foo.checkpoints", "s1", 0)
    if parent == "link":
        assert sample_dir.parent.is_symlink()
    else:
        assert sample_dir.parent.read_text() == "keep"
    assert sorted(p.name for p in outside.iterdir()) == ["kept", "s1__0"]
    assert (outside / "s1__0" / "kept").read_text() == "kept"


async def test_s3_resume_refuses_link_at_eval_staging_dir(
    cache_dir: Path, outside: Path, mock_s3: None
) -> None:
    """Resume through S3 refuses a linked eval staging dir before downloading."""
    log_location = "s3://test-bucket/logs/foo.eval"
    sample_dir = Path(
        sample_staging_dir("s3://test-bucket/logs/foo.checkpoints", "s1", 0)
    )
    (outside / "s1__0").mkdir(mode=0o700)
    (outside / "s1__0" / "kept").write_text("kept")
    _symlink(sample_dir.parent, outside)

    with (
        patch("inspect_ai.util._checkpoint.hydrate.copy_payload_files") as copy,
        pytest.raises(UnsafePathError, match="it is a link"),
    ):
        await hydrate(
            config=ResolvedCheckpointConfig(trigger=Manual()),
            log_location=log_location,
            sample_id="s1",
            epoch=0,
            resume_checkpoint=ResumeCheckpoint(attempt="resume"),
        )

    copy.assert_not_called()
    assert sorted(p.name for p in outside.iterdir()) == ["kept", "s1__0"]
    assert (outside / "s1__0" / "kept").read_text() == "kept"


async def test_staging_refuses_a_name_that_is_not_one_component(
    cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A staging name that would not name its own dir is refused.

    Windows rules are simulated: ``C:x`` names a drive there. Provisioning
    refuses it. Clearing has nothing to clear and returns, so a requeue's
    deletion does not fail the task: the sample fails when it provisions
    staging. Nothing is created.
    """
    monkeypatch.setattr(
        staging_dir_module,
        "is_single_component",
        lambda name: is_single_component(name, ntpath),
    )
    eval_dir = "s3://test-bucket/logs/C:x.checkpoints"
    with pytest.raises(ValueError, match="single local path component"):
        await ensure_sample_staging_dir(eval_dir, "s1", 0)
    await clear_sample_staging_dir(eval_dir, "s1", 0)
    assert list(cache_dir.iterdir()) == []


@pytest.mark.parametrize(
    "entry",
    ["repo", "in_repo", "strategy", "in_context", "config", "pin", "special"],
)
async def test_fresh_hydrate_refuses_unsafe_entry_in_reused_dir(
    tmp_path: Path, outside: Path, entry: str
) -> None:
    """A fresh sample finding a sample dir already in place checks it before use.

    Such a dir can be left in an existing checkpoints dir that a new log's
    name reuses. (A ``retry_on_error`` attempt with no committed checkpoint
    has its dir cleared and recreated instead.)
    """
    log_location = str(tmp_path / "logs" / "foo.eval")
    sample_root = tmp_path / "logs" / "foo.checkpoints" / "s1__0"
    (sample_root / "restic").mkdir(parents=True)
    match = "it is a link"
    if entry == "repo":
        _symlink(sample_root / "restic" / "host", outside)
    elif entry == "in_repo":
        _symlink(sample_root / "restic" / "host" / "data", outside)
    elif entry == "strategy":
        _symlink(sample_root / "restic" / "sandboxes" / "default" / "data", outside)
    elif entry == "in_context":
        _symlink(sample_root / "context" / "events.json", outside / "kept")
    elif entry == "config":
        _symlink(sample_root / "restic" / "restic-config.json", outside / "kept")
    elif entry == "pin":
        _symlink(sample_root / "restic" / "snapshot-strategies.json", outside / "kept")
    else:
        if not hasattr(os, "mkfifo"):
            pytest.skip("no FIFOs here")
        (sample_root / "archive" / "default").mkdir(parents=True)
        os.mkfifo(sample_root / "archive" / "default" / "pipe")
        match = "not a regular file or directory"

    with (
        patch(
            "inspect_ai.util._checkpoint.hydrate.resolve_sandbox_backup_paths",
            return_value=ResolvedBackupPaths(paths={}, unscopable={}),
        ),
        patch(
            "inspect_ai.util._checkpoint.hydrate.resolve_restic",
            return_value=Path("/nonexistent/restic"),
        ),
        patch("inspect_ai.util._checkpoint.hydrate.init_repo") as init_repo,
        pytest.raises(UnsafePathError, match=match),
    ):
        await hydrate(
            config=ResolvedCheckpointConfig(trigger=Manual()),
            log_location=log_location,
            sample_id="s1",
            epoch=0,
            resume_checkpoint=None,
        )

    init_repo.assert_not_called()
    assert sorted(p.name for p in outside.iterdir()) == ["kept"]
    # the scan runs before context/ is created
    assert (sample_root / "context").exists() == (entry == "in_context")


@pytest.mark.parametrize("entry", ["in_context", "repo", "archive", "config", "pin"])
async def test_resume_hydrate_refuses_link_in_payload(
    tmp_path: Path, outside: Path, entry: str
) -> None:
    """Resume checks the sample dir before restoring anything from it.

    That includes the restic config and the strategy pin, before either is read.
    """
    log_location = str(tmp_path / "logs" / "foo.eval")
    sample_root = tmp_path / "logs" / "foo.checkpoints" / "s1__0"
    sample_root.mkdir(parents=True)
    (sample_root / "ckpt-00001.json").write_text("{}")
    link = {
        "in_context": sample_root / "context" / "events.json",
        "repo": sample_root / "restic" / "host",
        "archive": sample_root / "sandboxes" / "default" / "archive" / "ckpt.tar.gz",
        "config": sample_root / "restic" / "restic-config.json",
        "pin": sample_root / "restic" / "snapshot-strategies.json",
    }[entry]
    link.parent.mkdir(parents=True, exist_ok=True)
    _symlink(link, outside / "kept" if entry != "repo" else outside)

    with (
        patch("inspect_ai.util._checkpoint.hydrate._inherit_restic_config") as inherit,
        patch("inspect_ai.util._checkpoint.hydrate.read_strategy_pin") as read_pin,
        pytest.raises(UnsafePathError, match="it is a link"),
    ):
        await hydrate(
            config=ResolvedCheckpointConfig(trigger=Manual()),
            log_location=log_location,
            sample_id="s1",
            epoch=0,
            resume_checkpoint=ResumeCheckpoint(attempt="resume"),
        )

    inherit.assert_not_called()
    read_pin.assert_not_called()
    assert (outside / "kept").read_text() == "kept"
