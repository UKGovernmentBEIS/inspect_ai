"""Async filesystem helpers local to the checkpointing subsystem.

Bridges to the project-wide :class:`AsyncFilesystem` for ops that
class doesn't yet expose. Kept here (rather than promoted to
``inspect_ai._util.asyncfiles``) until the S3 enablement step settles
the broader API.
"""

from __future__ import annotations

import os
from collections import deque
from typing import Any, Callable

import anyio.to_thread

from inspect_ai._util.asyncfiles import is_s3_filename
from inspect_ai._util.file import filesystem
from inspect_ai._util.nofollow import Directory, UnsafePathError, is_link, iter_files


async def async_mkdir(path: str, *, exist_ok: bool = True) -> None:
    """Async mkdir across local and remote filesystems.

    For S3 URLs this is a no-op — S3 has no directory concept; pack
    files are created directly under their full key. For everything
    else, delegates to the sync ``filesystem(path).mkdir(...)`` wrapper
    (which already handles fsspec's per-backend mkdir quirks) via
    ``anyio.to_thread.run_sync``.
    """
    if is_s3_filename(path):
        return
    await anyio.to_thread.run_sync(_mkdir_sync, path, exist_ok)


def _mkdir_sync(path: str, exist_ok: bool) -> None:
    filesystem(path).mkdir(path, exist_ok=exist_ok)


def is_local_path(path: str) -> bool:
    """Whether ``path`` is on the local filesystem (a plain path or ``file://`` URI)."""
    return not is_s3_filename(path) and filesystem(path).is_local()


def check_checkpoint_tree(location: str) -> None:
    """Refuse a link in a local checkpoints tree, as fsspec reads that tree.

    ``location`` is the sample checkpoints dir string the checkpoint metadata
    I/O uses; fsspec's local filesystem resolves it (a ``~`` expanded, a
    ``file://`` URI kept literal). The dir, its parent (the eval checkpoints
    dir) and every entry below it are examined without following links. A
    link (on Windows, a junction or other reparse point too), a parent or
    dir that is not a directory, or an entry that is not a regular file or
    directory raises :class:`~inspect_ai._util.nofollow.UnsafePathError`. A
    missing dir has nothing to check, and other filesystems are not checked.
    Links above the parent are followed.

    The step then uses the tree by path; a link put in place while it runs
    is not detected. A tree removed while it is scanned is scanned again.
    """
    if not is_local_path(location):
        return
    fs = filesystem(location).fs
    root = fs._strip_protocol(location)

    def scan() -> None:
        for path in (fs._parent(root), root):
            try:
                _check_info(fs.info(path), directory=True)
            except FileNotFoundError:
                return
        pending = [root]
        while pending:
            for info in fs.ls(pending.pop(), detail=True):
                if _check_info(info, directory=False):
                    pending.append(info["name"])

    _rescanning(scan)


def check_adoptable_dir(location: str) -> None:
    """Refuse an existing local checkpoints dir that Inspect must not adopt.

    Checked as fsspec resolves ``location``: an existing entry must be a
    directory, not a link, and on POSIX owned by the current user; anything
    else raises :class:`~inspect_ai._util.nofollow.UnsafePathError`. A
    missing dir, or one on another filesystem, passes.
    """
    if not is_local_path(location):
        return
    try:
        info = filesystem(location).fs.info(location)
    except FileNotFoundError:
        return
    _check_info(info, directory=True)
    if os.name == "posix" and info["uid"] != os.geteuid():
        raise UnsafePathError(
            f"Refusing to use {info['name']}: it is owned by another user."
        )


def _check_info(info: dict[str, Any], *, directory: bool) -> bool:
    """Raise for a link or an unexpected kind; return whether it is a directory."""
    name = info["name"]
    if info["islink"] or (os.name == "nt" and is_link(os.lstat(name))):
        raise UnsafePathError(f"Refusing to use {name}: it is a link.")
    if info["type"] == "directory":
        return True
    if directory:
        raise UnsafePathError(f"Refusing to use {name}: it is not a directory.")
    if info["type"] != "file":
        raise UnsafePathError(
            f"Refusing to use {name}: it is not a regular file or directory."
        )
    return False


def check_sample_dir(location: str) -> None:
    """Refuse a link in a local sample dir, as fsspec and as native code read it.

    Checkpoint files are read and written through fsspec, while restic and
    the snapshot strategies use ``location`` as a plain path, so the two can
    name different dirs (fsspec expands a leading ``~``). Each is checked
    (see :func:`check_checkpoint_tree`); other filesystems are not.
    """
    if not is_local_path(location):
        return
    check_checkpoint_tree(location)
    fsspec_path = filesystem(location).fs._strip_protocol(location)
    if _normalized(fsspec_path) != _normalized(location):
        check_native_tree(location)


def _normalized(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def check_native_tree(path: str) -> None:
    """Refuse a link in a local dir that native code uses by path.

    The same checks as :func:`check_checkpoint_tree`, on ``path`` as the OS
    reads it.
    """
    path = strip_trailing_separator(path)

    def scan() -> None:
        for directory in (os.path.dirname(path) or ".", path):
            try:
                Directory(directory).close()
            except FileNotFoundError:
                return
        deque(iter_files(path), maxlen=0)

    _rescanning(scan)


def _rescanning(scan: Callable[[], None]) -> None:
    """Run ``scan``, from the top again if an entry vanishes during it.

    A tree removed while it is scanned (a requeue's re-run deleting it) then
    has nothing left to check, and a partial scan never passes.
    """
    for attempt in range(3):
        try:
            scan()
            return
        except FileNotFoundError:
            if attempt == 2:
                raise


def strip_trailing_separator(path: str) -> str:
    """``path`` without trailing separators of this OS, so ``dirname()`` is its parent."""
    return path.rstrip(os.sep + (os.altsep or "")) or path
