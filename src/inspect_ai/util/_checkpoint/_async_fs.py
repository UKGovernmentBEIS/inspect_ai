"""Async filesystem helpers local to the checkpointing subsystem.

Bridges to the project-wide :class:`AsyncFilesystem` for ops that
class doesn't yet expose. Kept here (rather than promoted to
``inspect_ai._util.asyncfiles``) until the S3 enablement step settles
the broader API.
"""

from __future__ import annotations

import os
from collections import deque

import anyio.to_thread

from inspect_ai._util.asyncfiles import is_s3_filename
from inspect_ai._util.file import filesystem
from inspect_ai._util.nofollow import Directory, UnsafePathError, iter_files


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


def local_checkpoint_path(path: str) -> str:
    """The OS path that fsspec's local filesystem uses for a local ``path``.

    Checkpoint files are read and written through fsspec, which keeps a
    ``file://`` URI literal (no percent-decoding, ``#`` and ``?`` kept),
    expands a leading ``~`` and accepts ``local://``. Native operations on
    the same tree (link checks, directory creation, deletion, staging) use
    this so they reach the same directory.

    A plain path (no scheme, no leading ``~``) is returned unchanged, as the OS
    resolves it as fsspec does. A relative one stays relative: the result is
    also passed back to fsspec, which would read a ``::`` taken on from the
    working directory as a chained URL. On Windows a drive-relative path
    (``C:x``) takes fsspec's rule. Any other URI is returned unchanged,
    without constructing its filesystem.

    Raises:
        ValueError: resolving ``path`` put a ``::`` in it (from the working or
            home directory), which fsspec would read as a chained URL.
    """
    if not (
        path.startswith(("~", "file:", "local:"))
        or (os.name == "nt" and _is_drive_relative(path))
    ):
        return path
    resolved = str(filesystem(path).fs._strip_protocol(path))
    if "::" in resolved and "::" not in path:
        raise ValueError(
            f"Checkpoint location {path} resolves to {resolved}, which "
            "contains '::'; use a path without it."
        )
    return resolved


def _is_drive_relative(path: str) -> bool:
    return len(path) >= 2 and path[1] == ":" and path[2:3] not in ("/", "\\")


def check_sample_tree(sample_dir: str) -> None:
    """Refuse a link in a local sample checkpoints dir before a step uses it.

    The sample dir, its parent (the eval checkpoints or staging dir) and
    every entry below the sample dir are checked without following links:
    a link (a Windows junction included), or an entry that is not a
    regular file or directory, raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`. A missing dir
    has nothing to check. Links above the parent are followed.

    The step then uses the tree by path, as restic and the snapshot
    strategies do; a link put in place while it runs is not detected.
    Restic cleans a path lexically, so a path whose ``..`` components
    resolve to a different directory than the cleaned path is refused too.
    """
    path = local_checkpoint_path(sample_dir)
    # a trailing separator would make dirname() the dir itself
    path = path.rstrip("/\\") or path
    for directory in (os.path.dirname(path) or ".", path):
        try:
            Directory(directory).close()
        except FileNotFoundError:
            return
    deque(iter_files(path), maxlen=0)
    cleaned = os.path.normpath(path)
    if cleaned != path and not _same_dir(path, cleaned):
        raise UnsafePathError(
            f"Refusing to use {path}: it names a different directory than {cleaned}."
        )


def _same_dir(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except FileNotFoundError:
        return False
