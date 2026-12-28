"""Tests for the sample staging dir path computation and creation."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.nofollow import UnsafePathError
from inspect_ai.util._checkpoint import Manual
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
from inspect_ai.util._checkpoint.config import ResolvedCheckpointConfig
from inspect_ai.util._checkpoint.hydrate import hydrate
from inspect_ai.util._checkpoint.sandbox_paths import (
    ResolvedBackupPaths,
    SandboxBackupPaths,
)


@contextmanager
def _patch_cache_dir(tmp_path: Path) -> Iterator[None]:
    """Redirect ``inspect_cache_dir`` to a tmp directory."""

    def fake_cache_dir(subdir: str | None) -> Path:
        d = tmp_path / (subdir or "")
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
    """Hydrate creates the staging context dir 0700 and refuses a planted storage link."""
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

    assert stat.S_IMODE(Path(context_dir(str(sample_root))).stat().st_mode) == 0o700
    assert sorted(p.name for p in outside.iterdir()) == ["kept"]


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
