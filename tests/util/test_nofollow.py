"""Tests for the no-follow directory-handle file operations."""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from inspect_ai._util import nofollow
from inspect_ai._util.nofollow import (
    Directory,
    UnsafePathError,
    ensure_dir,
    is_link,
    is_temp_name,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX modes and owners")


def symlink(link: Path, target: Path) -> None:
    """Create a symbolic link, skipping where the platform does not allow it."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")


@pytest.fixture(params=["dir_fd", "lstat"])
def handles(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run a test with directory handles (POSIX) and with the lstat checks (Windows)."""
    if request.param == "dir_fd" and os.name != "posix":
        pytest.skip("directory handles are POSIX only")
    monkeypatch.setattr(nofollow, "_DIR_FD", request.param == "dir_fd")
    return str(request.param)


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory holding a file that a link might redirect to."""
    d = tmp_path / "outside"
    d.mkdir()
    (d / "target").write_bytes(b"outside")
    return d


@pytest.fixture
def work(tmp_path: Path) -> Path:
    d = tmp_path / "work"
    d.mkdir()
    return d


def test_directory_refuses_link_at_directory(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "linked", outside)
    with pytest.raises(UnsafePathError, match="it is a link"):
        Directory(work / "linked")


def test_directory_refuses_file(handles: str, work: Path) -> None:
    (work / "file").write_bytes(b"")
    with pytest.raises(UnsafePathError, match="not a directory"):
        Directory(work / "file")


def test_directory_follows_links_above_it(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "linked", outside)
    (outside / "sub").mkdir()
    with Directory(work / "linked" / "sub") as directory:
        assert directory.stat.st_ino == (outside / "sub").stat().st_ino


def test_directory_opens_current_directory_and_root(
    handles: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``.`` and a root have no last component to refuse as a link."""
    (work / "name").write_bytes(b"content")
    monkeypatch.chdir(work)
    with Directory(".") as directory, directory.open_file("name") as f:
        assert f.read() == b"content"
    root = Path(work.anchor)
    with Directory(root) as directory:
        assert os.path.samestat(directory.stat, root.stat())


def test_open_file_reads_nested_regular_file(handles: str, work: Path) -> None:
    (work / "a" / "b").mkdir(parents=True)
    (work / "a" / "b" / "c").write_bytes(b"content")
    with Directory(work) as directory, directory.open_file("a/b/c") as f:
        assert f.read() == b"content"


def test_open_file_missing_raises_file_not_found(handles: str, work: Path) -> None:
    with Directory(work) as directory, pytest.raises(FileNotFoundError):
        directory.open_file("missing")


def test_open_file_refuses_link_at_file_name(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "name", outside / "target")
    with Directory(work) as directory, pytest.raises(UnsafePathError, match="link"):
        directory.open_file("name")


def test_open_file_refuses_link_at_intermediate_directory(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "sub", outside)
    with Directory(work) as directory, pytest.raises(UnsafePathError, match="link"):
        directory.open_file("sub/target")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_open_file_refuses_non_regular_file(handles: str, work: Path) -> None:
    os.mkfifo(work / "fifo")
    with Directory(work) as directory:
        with pytest.raises(UnsafePathError, match="not a regular file"):
            directory.open_file("fifo")


@pytest.mark.parametrize("rel", ["", "..", "a/../b", "/abs"])
def test_open_file_rejects_invalid_names(handles: str, work: Path, rel: str) -> None:
    with Directory(work) as directory, pytest.raises(ValueError):
        directory.open_file(rel)


def test_create_file_refuses_link_at_name(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "name", outside / "target")
    symlink(work / "dangling", outside / "missing")
    with Directory(work) as directory:
        with pytest.raises(FileExistsError):
            directory.create_file("name")
        with pytest.raises(FileExistsError):
            directory.create_file("dangling")
    assert (outside / "target").read_bytes() == b"outside"
    assert not (outside / "missing").exists()


def test_write_file_replaces_link_at_name(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "name", outside / "target")
    with Directory(work) as directory:
        directory.write_file("name", b"new")
    assert not (work / "name").is_symlink()
    assert (work / "name").read_bytes() == b"new"
    assert (outside / "target").read_bytes() == b"outside"
    assert os.listdir(work) == ["name"]


def test_write_file_temp_names_are_unpredictable(
    handles: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []
    original = nofollow.temp_name

    def spy() -> str:
        created.append(original())
        return created[-1]

    monkeypatch.setattr(nofollow, "temp_name", spy)
    with Directory(work) as directory:
        directory.write_file("a", b"1")
        directory.write_file("a", b"2")
    assert len(created) == 2 and created[0] != created[1]
    assert all(is_temp_name(name) for name in created)
    assert os.listdir(work) == ["a"]
    assert (work / "a").read_bytes() == b"2"


def test_write_file_failed_create_keeps_existing_entry(
    handles: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A temp name that is already taken is left alone, not cleaned up."""
    taken = nofollow.temp_name()
    (work / taken).write_bytes(b"other")
    monkeypatch.setattr(nofollow, "temp_name", lambda: taken)
    with Directory(work) as directory:
        with pytest.raises(FileExistsError):
            directory.write_file("a", b"1")
    assert (work / taken).read_bytes() == b"other"
    assert not (work / "a").exists()


def test_replace_replaces_link_at_destination(
    handles: str, work: Path, outside: Path
) -> None:
    (work / "src").write_bytes(b"new")
    symlink(work / "dst", outside / "target")
    with Directory(work) as directory:
        directory.replace("src", "dst")
    assert not (work / "dst").is_symlink()
    assert (work / "dst").read_bytes() == b"new"
    assert (outside / "target").read_bytes() == b"outside"


def test_unlink_removes_link_not_target(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "name", outside / "target")
    with Directory(work) as directory:
        directory.unlink("name")
    assert not os.path.lexists(work / "name")
    assert (outside / "target").read_bytes() == b"outside"


def test_directory_replaced_after_opening(handles: str, tmp_path: Path) -> None:
    """Handles keep using the opened directory; lstat checks refuse the swap."""
    work = tmp_path / "work"
    work.mkdir()
    with Directory(work) as directory:
        work.rename(tmp_path / "moved")
        work.mkdir()
        if handles == "dir_fd":
            directory.write_file("name", b"x")
            assert (tmp_path / "moved" / "name").read_bytes() == b"x"
            assert not (work / "name").exists()
        else:
            with pytest.raises(UnsafePathError, match="removed or replaced"):
                directory.write_file("name", b"x")
            with pytest.raises(UnsafePathError, match="removed or replaced"):
                directory.open_file("name")
    assert os.listdir(work) == []


@posix_only
def test_ensure_dir_private_creates_0700(handles: str, tmp_path: Path) -> None:
    path = tmp_path / "a" / "private"
    ensure_dir(path, private=True)
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    ensure_dir(path, private=True)


@posix_only
def test_ensure_dir_private_refuses_open_mode(handles: str, tmp_path: Path) -> None:
    path = tmp_path / "private"
    path.mkdir()
    path.chmod(0o755)
    with pytest.raises(UnsafePathError, match="expected 0700"):
        ensure_dir(path, private=True)
    ensure_dir(path)


@posix_only
def test_ensure_dir_private_refuses_other_owner(
    handles: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)
    with pytest.raises(UnsafePathError, match="owned by another user"):
        ensure_dir(path, private=True)


@pytest.mark.parametrize("private", [True, False])
def test_ensure_dir_refuses_link(
    handles: str, tmp_path: Path, outside: Path, private: bool
) -> None:
    outside.chmod(0o700)
    symlink(tmp_path / "linked", outside)
    with pytest.raises(UnsafePathError, match="it is a link"):
        ensure_dir(tmp_path / "linked", private=private)
    symlink(tmp_path / "dangling", tmp_path / "missing")
    with pytest.raises(UnsafePathError, match="it is a link"):
        ensure_dir(tmp_path / "dangling", private=private)
    assert not (tmp_path / "missing").exists()


def test_is_link_detects_reparse_points() -> None:
    """Junctions pass ``islink()``; the reparse-point attribute identifies them."""

    def fake(mode: int, attributes: int) -> os.stat_result:
        return cast(
            os.stat_result,
            SimpleNamespace(st_mode=mode, st_file_attributes=attributes),
        )

    assert is_link(fake(stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT))
    assert is_link(fake(stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT))
    assert is_link(fake(stat.S_IFLNK, 0))
    assert not is_link(fake(stat.S_IFDIR, stat.FILE_ATTRIBUTE_DIRECTORY))


@pytest.fixture
def junction(tmp_path: Path, outside: Path) -> Iterator[Path]:
    if sys.platform != "win32":
        pytest.skip("directory junctions are Windows only")
    import _winapi

    path = tmp_path / "junction"
    _winapi.CreateJunction(str(outside), str(path))
    assert not path.is_symlink()
    yield path


def test_junction_is_refused(junction: Path, outside: Path, tmp_path: Path) -> None:
    with pytest.raises(UnsafePathError, match="it is a link"):
        Directory(junction)
    with pytest.raises(UnsafePathError, match="it is a link"):
        ensure_dir(junction, private=True)
    with Directory(tmp_path) as directory:
        with pytest.raises(UnsafePathError, match="link"):
            directory.open_file(f"{junction.name}/target")
    assert (outside / "target").read_bytes() == b"outside"


def test_subdir_opens_nested_directory(handles: str, work: Path) -> None:
    (work / "a" / "b").mkdir(parents=True)
    (work / "a" / "b" / "name").write_bytes(b"content")
    with Directory(work) as directory, directory.subdir("a/b") as sub:
        assert sub.path == work / "a" / "b"
        with sub.open_file("name") as f:
            assert f.read() == b"content"
        sub.sync()


def test_subdir_empty_returns_same_directory(handles: str, work: Path) -> None:
    (work / "name").write_bytes(b"content")
    with Directory(work) as directory:
        with directory.subdir("") as same:
            assert same.path == directory.path
            with same.open_file("name") as f:
                assert f.read() == b"content"
        # closing the empty-subdir handle does not close the original
        with directory.open_file("name") as f:
            assert f.read() == b"content"


@posix_only
def test_sync_tolerates_unsupported_directory_fsync(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unsupported(fd: int) -> None:
        raise OSError(errno.EINVAL, "cannot fsync a directory here")

    monkeypatch.setattr(os, "fsync", unsupported)
    with Directory(work) as directory:
        directory.sync()  # the rename already happened; not an error

    def io_error(fd: int) -> None:
        raise OSError(errno.EIO, "disk failure")

    monkeypatch.setattr(os, "fsync", io_error)
    with Directory(work) as directory, pytest.raises(OSError, match="disk failure"):
        directory.sync()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_open_file_update_refuses_fifo_without_blocking(
    handles: str, work: Path
) -> None:
    os.mkfifo(work / "fifo")
    with Directory(work) as directory:
        with pytest.raises(UnsafePathError, match="not a regular file"):
            directory.open_file_update("fifo")
        with pytest.raises(UnsafePathError, match="not a regular file"):
            directory.open_file("fifo")


def test_subdir_refuses_links(handles: str, work: Path, outside: Path) -> None:
    (work / "real").mkdir()
    symlink(work / "linked", outside)
    symlink(work / "real" / "linked", outside)
    with Directory(work) as directory:
        with pytest.raises(UnsafePathError, match="link"):
            directory.subdir("linked")
        with pytest.raises(UnsafePathError, match="link"):
            directory.subdir("real/linked")
        with pytest.raises(FileNotFoundError):
            directory.subdir("missing")


def test_open_file_update_writes_opened_file(handles: str, work: Path) -> None:
    (work / "sub").mkdir()
    target = work / "sub" / "name"
    target.write_bytes(b"before")
    with Directory(work) as directory, directory.open_file_update("sub/name") as f:
        assert f.read() == b"before"
        f.seek(0)
        f.write(b"after!")
    assert target.read_bytes() == b"after!"


def test_open_file_update_refuses_links_and_missing(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "name", outside / "target")
    symlink(work / "linked", outside)
    with Directory(work) as directory:
        with pytest.raises(UnsafePathError, match="link"):
            directory.open_file_update("name")
        with pytest.raises(UnsafePathError, match="link"):
            directory.open_file_update("linked/target")
        with pytest.raises(FileNotFoundError):
            directory.open_file_update("missing")
    assert (outside / "target").read_bytes() == b"outside"


def test_lstat_reports_link_and_refuses_linked_parent(
    handles: str, work: Path, outside: Path
) -> None:
    (work / "sub").mkdir()
    (work / "sub" / "name").write_bytes(b"content")
    symlink(work / "sub" / "link", outside / "target")
    symlink(work / "linked", outside)
    with Directory(work) as directory:
        assert stat.S_ISREG(directory.lstat("sub/name").st_mode)
        assert is_link(directory.lstat("sub/link"))
        with pytest.raises(UnsafePathError, match="link"):
            directory.lstat("linked/target")
        with pytest.raises(FileNotFoundError):
            directory.lstat("sub/missing")
