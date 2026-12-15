"""Tests for the no-follow directory-handle file operations."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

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
def test_open_file_refuses_non_regular_file(
    handles: str, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A special entry (a FIFO stands in for a device) is refused before it is opened."""
    os.mkfifo(work / "fifo")
    opened: list[str] = []
    real_open = os.open

    def recording_open(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(os.fspath(path))
        return real_open(path, *args, **kwargs)

    with Directory(work) as directory:
        monkeypatch.setattr(os, "open", recording_open)
        with pytest.raises(UnsafePathError, match="not a regular file"):
            directory.open_file("fifo")
    assert not [p for p in opened if os.path.basename(p) == "fifo"]


def test_subdir_opens_nested_directory(handles: str, work: Path) -> None:
    (work / "a" / "b").mkdir(parents=True)
    (work / "a" / "b" / "c").write_bytes(b"content")
    with Directory(work) as directory, directory.subdir("a/b") as sub:
        assert sub.path == work / "a" / "b"
        with sub.open_file("c") as f:
            assert f.read() == b"content"


@pytest.mark.parametrize("rel", ["sub", "sub/inner", "real/sub"])
def test_subdir_refuses_link_at_any_component(
    handles: str, work: Path, outside: Path, rel: str
) -> None:
    (outside / "inner").mkdir()
    (work / "real").mkdir()
    symlink(work / "sub", outside)
    symlink(work / "real" / "sub", outside)
    with Directory(work) as directory, pytest.raises(UnsafePathError, match="link"):
        directory.subdir(rel).close()


def test_mkdir_creates_directory_and_refuses_existing_link(
    handles: str, work: Path, outside: Path
) -> None:
    symlink(work / "link", outside)
    with Directory(work) as directory:
        directory.mkdir("new")
        with pytest.raises(FileExistsError):
            directory.mkdir("new")
        with pytest.raises(FileExistsError):
            directory.mkdir("link")
    assert (work / "new").is_dir()
    assert sorted(p.name for p in outside.iterdir()) == ["target"]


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


@posix_only
def test_write_file_keeps_mode_of_replaced_file(work: Path) -> None:
    (work / "name").write_bytes(b"old")
    (work / "name").chmod(0o600)
    with Directory(work) as directory:
        directory.write_file("name", b"new")
    assert (work / "name").read_bytes() == b"new"
    assert stat.S_IMODE((work / "name").stat().st_mode) == 0o600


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


def test_drive_qualified_names_refused_on_windows(
    handles: str, monkeypatch: pytest.MonkeyPatch, work: Path
) -> None:
    monkeypatch.setattr(nofollow, "_WINDOWS_NAMES", True)
    with Directory(work) as directory:
        for name in ("C:x", "a\\b"):
            with pytest.raises(ValueError, match="Invalid file name"):
                directory.mkdir(name)
            with pytest.raises(ValueError, match="Invalid file name"):
                directory.create_file(name)
            with pytest.raises(ValueError, match="Invalid file name"):
                directory.open_file(f"sub/{name}")
    assert os.listdir(work) == []


@posix_only
def test_ensure_dir_owned_skips_owner_check_on_create(
    handles: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory just created is not checked for its owner (some mounts map it)."""
    monkeypatch.setattr(os, "geteuid", lambda: -1)
    ensure_dir(tmp_path / "new", owned=True)
    assert (tmp_path / "new").is_dir()


@posix_only
def test_ensure_dir_owned_refuses_other_owner(
    handles: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "owned"
    path.mkdir()
    ensure_dir(path, owned=True)
    monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)
    with pytest.raises(UnsafePathError, match="owned by another user"):
        ensure_dir(path, owned=True)
    ensure_dir(path)


@posix_only
def test_open_file_refuses_socket(work: Path) -> None:
    import socket

    try:
        sock = socket.socket(socket.AF_UNIX)
    except OSError as ex:
        pytest.skip(f"cannot create a socket here: {ex}")
    try:
        sock.bind(str(work / "sock"))
    except OSError as ex:
        sock.close()
        pytest.skip(f"cannot bind a socket here: {ex}")
    try:
        with Directory(work) as directory:
            with pytest.raises(UnsafePathError, match="not a regular file"):
                directory.open_file("sock")
    finally:
        sock.close()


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
