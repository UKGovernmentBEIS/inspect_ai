"""File operations that do not follow symbolic links.

On POSIX, :class:`Directory` holds an open handle to a directory and opens,
creates, renames and removes entries relative to it (``dir_fd``), with
``O_NOFOLLOW`` on every name. A link at an entry name, or a directory
replaced after it was opened, cannot redirect the operation.

Windows has neither ``O_NOFOLLOW`` nor ``dir_fd``. There each name is checked
with ``lstat`` before use, and the directory is checked to still be the one
opened. Directory junctions and other reparse points pass
``os.path.islink()``, so any entry with ``FILE_ATTRIBUTE_REPARSE_POINT`` counts
as a link. The check and the use are separate calls.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, cast

_DIR_FD = os.name == "posix"
"""Use directory handles and ``O_NOFOLLOW`` (POSIX); otherwise ``lstat`` checks."""

_BINARY = getattr(os, "O_BINARY", 0)

TEMP_PREFIX = ".inspect-"
TEMP_SUFFIX = ".tmp"


class UnsafePathError(OSError):
    """A path is a link, or not the kind of entry the operation requires."""


def is_link(st: os.stat_result) -> bool:
    """Whether ``st`` (from ``lstat``) is a symbolic link or a Windows reparse point."""
    attributes: int = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or bool(
        attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def temp_name() -> str:
    """An unpredictable name for a temporary file."""
    return f"{TEMP_PREFIX}{secrets.token_hex(16)}{TEMP_SUFFIX}"


def is_temp_name(name: str) -> bool:
    """Whether ``name`` has the form :func:`temp_name` produces."""
    return name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX)


def open_dir(name: str | Path, *, parent: int | None = None) -> int:
    """Open a directory handle (POSIX).

    With ``parent``, ``name`` is relative to it and a link there is refused
    (``ENOTDIR`` or ``ELOOP``). Without it, links in ``name`` are followed.
    Opened for search only where the platform allows, so a directory the
    caller cannot list can still be held.
    """
    flags = os.O_DIRECTORY | (os.O_NOFOLLOW if parent is not None else 0)
    # Darwin's fcntl.h defines O_SEARCH as O_EXEC | O_DIRECTORY.
    search = getattr(
        os,
        "O_SEARCH",
        getattr(os, "O_PATH", 0x40000000 if sys.platform == "darwin" else 0),
    )
    if search:
        try:
            return os.open(name, flags | search, dir_fd=parent)
        except OSError as ex:
            if ex.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
    return os.open(name, flags | os.O_RDONLY, dir_fd=parent)


def same_entry(parent: int, name: str, fd: int) -> bool:
    """Whether ``name`` in the directory ``parent`` is still the object open as ``fd``."""
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return os.path.samestat(current, os.fstat(fd))


def write_via_temp(
    dir_fd: int,
    name: str,
    data: bytes,
    mode: int = 0o666,
    *,
    keep_mode: int | None = None,
    fsync: bool = False,
) -> None:
    """Replace ``name`` in ``dir_fd`` with ``data`` (POSIX).

    Written to an exclusively created temporary file in the same directory,
    then renamed over ``name``. A link at ``name`` is replaced, not followed.
    ``keep_mode`` sets the exact mode, whatever the umask.
    """
    temp = temp_name()
    fd = os.open(
        temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=dir_fd
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            if keep_mode is not None:
                os.fchmod(stream.fileno(), keep_mode)
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        if fsync:
            _sync_dir(dir_fd)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=dir_fd)
        raise


def _sync_dir(dir_fd: int) -> None:
    """Flush the entries of the directory open as ``dir_fd`` to disk (POSIX).

    A directory that cannot be read, or a filesystem that cannot sync one, is
    not an error. A failed sync is.
    """
    try:
        # dir_fd can be open for search only, which cannot be synced
        readable = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)
    except PermissionError:
        return
    try:
        os.fsync(readable)
    except OSError as ex:
        if ex.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
    finally:
        os.close(readable)


def ensure_dir(path: str | Path, *, private: bool = False) -> None:
    """Create the directory ``path`` if absent, and refuse a link there.

    Missing parents are created as usual. An existing entry at ``path`` must
    be a directory, not a link. With ``private``, ``path`` is created with
    mode ``0700`` and, on POSIX, must be owned by the current user and give
    no access to group or others. Anything else raises
    :class:`UnsafePathError`; nothing is repaired.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with suppress(FileExistsError):
        if private:
            os.mkdir(path, 0o700)
        else:
            os.mkdir(path)
    with Directory(path) as directory:
        st = directory.stat
    if private and os.name == "posix":
        if st.st_uid != os.geteuid():
            raise UnsafePathError(
                f"Refusing to use {path}: it is owned by another user."
            )
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise UnsafePathError(
                f"Refusing to use {path}: its mode is "
                f"{stat.S_IMODE(st.st_mode):04o}, expected 0700."
            )


class Directory:
    """A directory whose entries are used without following links.

    Opening refuses a link at the last component of the path; links above it
    are followed. The current directory (``.``) and a filesystem root have
    no last component and are opened as they are. Entry names are single
    components; :meth:`open_file` also accepts a ``/``-separated relative path
    and follows no link along it.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None
        try:
            if _DIR_FD:
                if self.path.name:
                    parent = open_dir(self.path.parent)
                    try:
                        self._fd = open_dir(self.path.name, parent=parent)
                    finally:
                        os.close(parent)
                else:
                    # "." or a filesystem root: there is no name to be a link
                    self._fd = open_dir(self.path)
                self._stat = os.fstat(self._fd)
            else:
                self._stat = os.lstat(self.path)
        except OSError as ex:
            if ex.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _refused(self.path, "directory") from ex
            raise
        if is_link(self._stat) or not stat.S_ISDIR(self._stat.st_mode):
            self.close()
            raise _refused(self.path, "directory")

    @property
    def stat(self) -> os.stat_result:
        """The directory's status when it was opened."""
        return self._stat

    def close(self) -> None:
        """Close the directory handle."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> Directory:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def open_file(self, rel: str, *, update: bool = False) -> BinaryIO:
        """Open the regular file at ``rel`` for reading, or with ``update`` for both.

        ``rel`` is ``/``-separated and relative to this directory. A link at
        any component, or anything but a regular file at the end, raises
        :class:`UnsafePathError`. A missing file raises ``FileNotFoundError``.
        """
        *dirs, name = _parts(rel)
        flags = (os.O_RDWR if update else os.O_RDONLY) | _BINARY
        mode = "r+b" if update else "rb"
        if self._fd is None:
            self._check()
            path = self.path
            for part in dirs:
                path = path / part
                st = os.lstat(path)
                if is_link(st) or not stat.S_ISDIR(st.st_mode):
                    raise _refused(path, "directory")
            path = path / name
            st = os.lstat(path)
            if is_link(st) or not stat.S_ISREG(st.st_mode):
                raise _refused(path, "regular file")
            fd = os.open(path, flags)
            if not os.path.samestat(os.fstat(fd), st):
                os.close(fd)
                raise UnsafePathError(f"{path} was replaced while it was opened.")
            return cast(BinaryIO, os.fdopen(fd, mode))
        opened: list[int] = []
        try:
            current = self._fd
            path = self.path
            for part in dirs:
                path = path / part
                try:
                    current = open_dir(part, parent=current)
                except OSError as ex:
                    if ex.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise _refused(path, "directory") from ex
                    raise
                opened.append(current)
            path = path / name
            try:
                fd = os.open(
                    name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current
                )
            except OSError as ex:
                if ex.errno == errno.ELOOP:
                    raise _refused(path, "regular file") from ex
                raise
        finally:
            for handle in opened:
                os.close(handle)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise _refused(path, "regular file")
        return cast(BinaryIO, os.fdopen(fd, mode))

    def create_file(self, name: str, mode: int = 0o666) -> BinaryIO:
        """Create ``name`` for writing; fail if any entry, a link included, has that name."""
        _check_name(name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY
        if self._fd is None:
            self._check()
            fd = os.open(self.path / name, flags, mode)
        else:
            fd = os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=self._fd)
        return os.fdopen(fd, "wb")

    def write_file(self, name: str, data: bytes, mode: int = 0o666) -> None:
        """Replace ``name`` with ``data`` through a temporary file and a rename.

        The temporary file has an unpredictable name and is created
        exclusively. A link at ``name`` is replaced, not written through.
        """
        _check_name(name)
        if self._fd is not None:
            write_via_temp(self._fd, name, data, mode)
            return
        temp = temp_name()
        stream = self.create_file(temp, mode)
        try:
            with stream:
                stream.write(data)
            self.replace(temp, name)
        except BaseException:
            with suppress(FileNotFoundError):
                self.unlink(temp)
            raise

    def replace(self, src: str, dst: str) -> None:
        """Rename ``src`` to ``dst``; a link at ``dst`` is replaced, not followed."""
        _check_name(src)
        _check_name(dst)
        if self._fd is None:
            self._check()
            os.replace(self.path / src, self.path / dst)
        else:
            os.replace(src, dst, src_dir_fd=self._fd, dst_dir_fd=self._fd)

    def unlink(self, name: str) -> None:
        """Remove the entry ``name`` (a link itself, not its target)."""
        _check_name(name)
        if self._fd is None:
            self._check()
            os.unlink(self.path / name)
        else:
            os.unlink(name, dir_fd=self._fd)

    def remove_file(self, rel: str) -> None:
        """Remove the entry at ``rel``, following no link along it.

        ``rel`` is ``/``-separated and relative to this directory. A link at
        its last component is removed itself, not its target; a link above
        that raises :class:`UnsafePathError`.
        """
        *dirs, name = _parts(rel)
        with self._descend(dirs) as (path, fd):
            if fd is None:
                os.unlink(path / name)
            else:
                os.unlink(name, dir_fd=fd)

    def replace_file(self, rel: str, data: bytes, *, fsync: bool = False) -> None:
        """Replace the regular file at ``rel`` with ``data``, keeping its mode.

        ``rel`` is as for :meth:`remove_file`. The data is written to a
        temporary file beside it and renamed into place.
        """
        *dirs, name = _parts(rel)
        with self._descend(dirs) as (path, fd):
            st = (
                os.lstat(path / name)
                if fd is None
                else os.stat(name, dir_fd=fd, follow_symlinks=False)
            )
            if is_link(st) or not stat.S_ISREG(st.st_mode):
                raise _refused(path / name, "regular file")
            if fd is None:
                with Directory(path) as parent:
                    parent.write_file(name, data)
            else:
                write_via_temp(
                    fd,
                    name,
                    data,
                    st.st_mode & 0o777,
                    keep_mode=stat.S_IMODE(st.st_mode),
                    fsync=fsync,
                )

    @contextmanager
    def _descend(self, dirs: list[str]) -> Iterator[tuple[Path, int | None]]:
        """The directory reached through ``dirs``, refusing a link at each.

        The handle is ``None`` on Windows, where each name is only checked.
        """
        path = self.path
        if self._fd is None:
            self._check()
            for part in dirs:
                path = path / part
                st = os.lstat(path)
                if is_link(st) or not stat.S_ISDIR(st.st_mode):
                    raise _refused(path, "directory")
            yield path, None
            return
        opened: list[int] = []
        try:
            current = self._fd
            for part in dirs:
                path = path / part
                try:
                    current = open_dir(part, parent=current)
                except OSError as ex:
                    if ex.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise _refused(path, "directory") from ex
                    raise
                opened.append(current)
            yield path, current
        finally:
            for handle in opened:
                os.close(handle)

    def _check(self) -> None:
        """Without a handle, confirm the path still names the directory opened."""
        try:
            current = os.lstat(self.path)
        except FileNotFoundError:
            current = None
        if current is None or not os.path.samestat(current, self._stat):
            raise UnsafePathError(f"{self.path} was removed or replaced.")


def _refused(path: Path, expected: str) -> UnsafePathError:
    try:
        link = is_link(os.lstat(path))
    except OSError:
        link = False
    what = "a link" if link else f"not a {expected}"
    return UnsafePathError(f"Refusing to use {path}: it is {what}.")


def _check_name(name: str) -> None:
    if name in ("", ".", "..") or "/" in name or os.sep in name:
        raise ValueError(f"Invalid file name: {name!r}")


def _parts(rel: str) -> list[str]:
    parts = rel.split("/")
    for part in parts:
        _check_name(part)
    return parts
