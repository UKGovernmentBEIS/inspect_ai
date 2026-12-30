"""Rooted access to a standalone viewer's local log directory.

The standalone viewer without authorization serves one log directory.
Checking that a requested path resolves inside that directory and then
opening it by name leaves a gap: a link swapped in between the check and
the open redirects the operation. :class:`LocalLogDir` closes the gap by
opening the directory once per operation and opening each entry relative
to it, following no link below the directory itself
(:class:`inspect_ai._util.nofollow.Directory`).

The log directory itself may be a link, and a request may name a file
through that link or through the directory's real path; both are accepted
and opened under the real directory. Links below the directory — to files
inside it as much as outside it — are refused: there is no way to open
through one without giving up the guarantee above.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO

from inspect_ai._util.file import filesystem
from inspect_ai._util.nofollow import Directory, UnsafePathError, is_link

_WINDOWS = os.name == "nt"
_DRIVE = re.compile(r"([A-Za-z]:)/(.*)", re.DOTALL)
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def local_log_dir(log_dir: str) -> LocalLogDir | None:
    """A rooted handle for ``log_dir`` if it is a plain local path, else None.

    Remote directories (``s3://`` and the like) and wrapped local paths
    (``simplecache::file://...``) return None; their handling is unchanged.
    """
    try:
        if not filesystem(log_dir).is_local():
            return None
    except Exception:
        return None
    return LocalLogDir(log_dir)


class LocalLogDir:
    """Log files opened relative to one local directory, following no links."""

    def __init__(self, log_dir: str) -> None:
        fs = filesystem(log_dir)
        if not fs.is_local():
            raise ValueError(f"Not a local log directory: {log_dir}")
        self._alias = str(fs.fs._strip_protocol(log_dir))

    def rel_parts(self, file: str) -> tuple[str, ...]:
        """``file`` as components relative to the log directory.

        Accepts the directory as named (which may be a link) or by its real
        path. Anything else — a remote or wrapped URL, a path outside the
        directory, ``..`` components, the directory itself — raises
        :class:`UnsafePathError` with a message that names no server path.
        """
        try:
            fs = filesystem(file)
        except Exception:
            raise UnsafePathError("Path is outside the log directory.") from None
        if not fs.is_local():
            raise UnsafePathError("Path is outside the log directory.")
        candidate = _split(str(fs.fs._strip_protocol(file)))
        if self._is_single_file():
            # A log directory may name one .json log file (the listing
            # returns just it); only that file is in scope, opened in its
            # real parent directory.
            real = _split(os.path.realpath(self._alias))
            if candidate in {_split(self._alias), real}:
                return (real[1][-1],)
            raise UnsafePathError("Path is outside the log directory.")
        roots = {_split(self._alias), _split(os.path.realpath(self._alias))}
        # The longest matching root wins: when the named directory is a
        # link into its own parent, the shorter (real) root would leave
        # the link itself as a component to refuse.
        for anchor, root_parts in sorted(
            roots, key=lambda root: len(root[1]), reverse=True
        ):
            if candidate[0] != anchor or len(candidate[1]) <= len(root_parts):
                continue
            if all(
                os.path.normcase(part) == os.path.normcase(root_part)
                for part, root_part in zip(candidate[1], root_parts)
            ):
                parts = candidate[1][len(root_parts) :]
                for part in parts:
                    _validate_part(part)
                return parts
        raise UnsafePathError("Path is outside the log directory.")

    def open_read(self, file: str) -> BinaryIO:
        """Open ``file`` for reading; the stream is the file that was checked."""
        parts = self.rel_parts(file)
        with self._root() as root:
            return root.open_file("/".join(parts))

    def open_read_in_dir(self, dir: str, name: str) -> BinaryIO:
        """Open ``name`` in ``dir``, for the ``flow.yaml``/manifest reads.

        ``dir`` may name a directory in the log directory by its full path
        (as a log file is named), by a path relative to the log directory,
        or be empty or ``/`` for the log directory itself. A log directory
        naming one ``.json`` file has only that file in scope, so these
        reads are refused there.
        """
        if self._is_single_file():
            raise UnsafePathError("Path is outside the log directory.")
        if dir in ("", "/"):
            parts: tuple[str, ...] = (name,)
        elif "://" in dir or "::" in dir or dir.startswith("~"):
            try:
                fs = filesystem(dir)
            except Exception:
                raise UnsafePathError("Path is outside the log directory.") from None
            if not fs.is_local():
                raise UnsafePathError("Path is outside the log directory.")
            parts = self.rel_parts(f"{dir.rstrip('/')}/{name}")
        else:
            # Split the path as written: stripping the protocol of a
            # relative path would resolve it against the process's working
            # directory instead of the log directory.
            anchor, dir_parts = _split(dir)
            if anchor:
                parts = self.rel_parts(f"{dir.rstrip('/')}/{name}")
            else:
                for part in dir_parts:
                    _validate_part(part)
                parts = (*dir_parts, name)
        with self._root() as root:
            return root.open_file("/".join(parts))

    def open_update(self, file: str) -> BinaryIO:
        """Open ``file`` for reading and writing in place, following no link."""
        parts = self.rel_parts(file)
        with self._root() as root:
            return root.open_file_update("/".join(parts))

    def stat(self, file: str) -> os.stat_result:
        """Status of ``file``, refusing a link or anything but a regular file."""
        parts = self.rel_parts(file)
        with self._root() as root:
            st = root.lstat("/".join(parts))
        if is_link(st) or not stat.S_ISREG(st.st_mode):
            raise UnsafePathError("Path is not a regular log file.")
        return st

    def delete(self, file: str) -> None:
        """Delete ``file``; a link there is refused and left in place."""
        with self.parent(file) as (parent, name):
            st = parent.lstat(name)
            if is_link(st) or not stat.S_ISREG(st.st_mode):
                raise UnsafePathError("Path is not a regular log file.")
            if _WINDOWS:
                # Do not hold the file open across the unlink: a plain
                # Windows open does not request FILE_SHARE_DELETE, so it
                # would make the unlink itself fail. Re-check the entry's
                # identity instead; the check and the unlink remain
                # separate calls there, as with every Windows operation.
                current = parent.lstat(name)
                if (
                    is_link(current)
                    or not stat.S_ISREG(current.st_mode)
                    or not os.path.samestat(current, st)
                ):
                    raise UnsafePathError("Path is not a regular log file.")
                parent.unlink(name)
                return
            # Hold the file open across the unlink, and confirm the entry
            # is still that file: a link or a different file swapped in
            # after the check is refused and left in place, never removed
            # (and a link's target is never touched either way).
            with parent.open_file(name) as stream:
                current = parent.lstat(name)
                if (
                    is_link(current)
                    or not stat.S_ISREG(current.st_mode)
                    or not os.path.samestat(current, st)
                    or not os.path.samestat(os.fstat(stream.fileno()), st)
                ):
                    raise UnsafePathError("Path is not a regular log file.")
                parent.unlink(name)

    @contextmanager
    def parent(self, file: str) -> Iterator[tuple[Directory, str]]:
        """The opened directory holding ``file``, and ``file``'s entry name.

        Intermediate components are opened one by one without following
        links, so operations in the yielded directory act on the file the
        request named.
        """
        *dirs, name = self.rel_parts(file)
        with self._root() as root:
            if not dirs:
                yield root, name
            else:
                with root.subdir("/".join(dirs)) as parent:
                    yield parent, name

    def _is_single_file(self) -> bool:
        return os.path.isfile(self._alias)

    def _root(self) -> Directory:
        # Resolved per operation: the directory may not exist when the
        # viewer starts, and the operator's link to it stays usable.
        real = os.path.realpath(self._alias)
        if self._is_single_file():
            real = os.path.dirname(real) or os.sep
        return Directory(real)


def _split(path: str) -> tuple[str, tuple[str, ...]]:
    """An anchor and components for a local path, refusing traversal.

    ``.`` and empty components are dropped. ``..`` is refused rather than
    collapsed: collapsing it lexically is wrong when an earlier component
    is a link, and a log file name never needs it.
    """
    if "\x00" in path:
        raise UnsafePathError("Path is outside the log directory.")
    if _WINDOWS:
        path = path.replace("\\", "/")
    anchor = ""
    rest = path
    drive = _DRIVE.match(path)
    if drive is not None:
        anchor = os.path.normcase(drive.group(1))
        rest = drive.group(2)
    elif path.startswith("//"):
        parts = [part for part in path.split("/") if part not in ("", ".")]
        if len(parts) < 2:
            raise UnsafePathError("Path is outside the log directory.")
        anchor = "//" + "/".join(os.path.normcase(part) for part in parts[:2])
        return anchor, _components(parts[2:])
    elif path.startswith("/"):
        anchor = "/"
        rest = path[1:]
    return anchor, _components(rest.split("/"))


def _components(parts: list[str]) -> tuple[str, ...]:
    if ".." in parts:
        raise UnsafePathError("Path is outside the log directory.")
    return tuple(part for part in parts if part not in ("", "."))


def _validate_part(part: str) -> None:
    """Refuse a component Windows would read as a different entry."""
    if not _WINDOWS:
        return
    if (
        ":" in part  # alternate data stream, or a drive-relative name
        or part.endswith((".", " "))  # stripped by Windows name parsing
        or part.split(".")[0].upper() in _WINDOWS_RESERVED
        or any(char in part for char in '<>"|?*')
        or any(ord(char) < 32 for char in part)
    ):
        raise UnsafePathError("Path is outside the log directory.")
