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
from inspect_ai._util.file import filesystem, local_path
from inspect_ai._util.nofollow import Directory, iter_files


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


def check_checkpoint_location(path: str) -> None:
    """Refuse a checkpoint location that native file operations would misread.

    They do not resolve a ``local:`` URI, expand a leading ``~`` or resolve
    a ``file:`` URI without ``//`` (as ``file:///`` becomes once a name is
    joined onto it). They decode a ``file://`` URI where fsspec does not,
    so one with ``%``, ``#`` or ``?`` would name a different directory.

    Raises:
        ValueError: ``path`` is one of those forms.
    """
    if (
        path.startswith(("local:", "~"))
        or (path.startswith("file:") and not path.startswith("file://"))
        or (path.startswith("file://") and any(c in path for c in "%#?"))
    ):
        raise ValueError(
            f"Checkpoint location {path} is not supported: use a plain path "
            "without a leading '~', or a file:// URI below the root and "
            "without '%', '#' or '?'."
        )


def is_local_path(path: str) -> bool:
    """Whether ``path`` is on the local filesystem (a plain path or ``file://`` URI).

    Raises:
        ValueError: ``path`` is not a supported checkpoint location (see
            :func:`check_checkpoint_location`).
    """
    if is_s3_filename(path) or not filesystem(path).is_local():
        return False
    check_checkpoint_location(path)
    return True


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
    """
    path = local_path(sample_dir)
    for directory in (os.path.dirname(path) or ".", path):
        try:
            Directory(directory).close()
        except FileNotFoundError:
            return
    deque(iter_files(path), maxlen=0)
