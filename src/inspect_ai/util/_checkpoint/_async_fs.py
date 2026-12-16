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


def is_local_path(path: str) -> bool:
    """Whether ``path`` is on the local filesystem (a plain path or ``file://`` URI)."""
    return not is_s3_filename(path) and filesystem(path).is_local()


def local_checkpoint_path(path: str) -> str:
    """The OS path that fsspec's local filesystem uses for a local URI.

    Checkpoint files are read and written through fsspec, which keeps a
    ``file://`` URI literal (no percent-decoding, ``#`` and ``?`` kept) and
    accepts ``local://``. Native operations on the same tree (link checks,
    directory creation, deletion, staging) use this so they reach the same
    directory.

    Only ``file://`` and ``local://`` URIs are converted. Any other path or
    URI is returned unchanged. For a leading ``~`` or a path containing
    ``::``, native calls and fsspec can then address different directories
    (fsspec expands ``~`` and reads ``::`` as a chained URL).
    """
    if not path.startswith(("file://", "local://")):
        return path
    return str(filesystem(path).fs._strip_protocol(path))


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
    path = local_checkpoint_path(sample_dir)
    # a trailing separator would make dirname() the dir itself
    path = path.rstrip("/\\") or path
    for directory in (os.path.dirname(path) or ".", path):
        try:
            Directory(directory).close()
        except FileNotFoundError:
            return
    deque(iter_files(path), maxlen=0)
