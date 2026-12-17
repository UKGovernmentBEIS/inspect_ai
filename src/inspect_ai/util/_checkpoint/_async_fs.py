"""Async filesystem helpers local to the checkpointing subsystem.

Bridges to the project-wide :class:`AsyncFilesystem` for ops that
class doesn't yet expose. Kept here (rather than promoted to
``inspect_ai._util.asyncfiles``) until the S3 enablement step settles
the broader API.
"""

from __future__ import annotations

import os
from collections import deque
from typing import Callable

import anyio.to_thread

from inspect_ai._util.asyncfiles import is_s3_filename
from inspect_ai._util.file import filesystem, url_protocol
from inspect_ai._util.log_layout import is_local_location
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
    """Whether ``path`` is on the local filesystem (a plain path or ``file://`` URI).

    Decided from the spelling, so no remote client is created.
    """
    return is_local_location(path)


def require_plain_local(action: str, *paths: str) -> None:
    """Raise ``ValueError`` for a local URI or a chained URL among ``paths``.

    Checkpoint steps check and use a local side as a plain path, as
    ``eval_checkpoints_dir`` returns it. A ``file:`` or ``local:`` URI, in
    any spelling, or a local path holding ``::`` (a chained URL to fsspec)
    would be read differently by fsspec and by the native checks, so it is
    refused.
    """
    for path in paths:
        if url_protocol(path) in ("file", "local") or path.startswith(
            ("file:", "local:")
        ):
            raise ValueError(
                f"{action}: {path} is a local URI; expected a plain path "
                "(see eval_checkpoints_dir)."
            )
        if is_local_path(path) and "::" in path:
            raise ValueError(
                f"{action}: {path} holds '::', which fsspec reads as a chained URL."
            )


def check_checkpoint_tree(path: str) -> None:
    """Refuse a link in a local sample checkpoints dir.

    ``path`` is a sample checkpoints dir or sample staging dir, a plain
    path (see ``eval_checkpoints_dir``). The dir, its parent (the eval
    checkpoints dir) and every entry below it are examined without
    following links. A link (on Windows, a junction or other reparse point
    too), dangling or not, a parent or dir that is not a directory, or an
    entry that is neither a regular file nor a directory raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`. A missing dir has
    nothing to check, and other filesystems are not checked. Links above the
    parent are followed.

    The step then uses the tree by path; a link put in place while it runs
    is not detected. A tree removed while it is scanned is scanned again.
    """
    if not is_local_path(path):
        return
    path = strip_trailing_separator(path)

    def scan() -> None:
        for directory in (os.path.dirname(path) or ".", path):
            try:
                Directory(directory).close()
            except FileNotFoundError:
                return
        deque(iter_files(path), maxlen=0)

    _rescanning(scan)


def check_adoptable_dir(path: str) -> None:
    """Refuse an existing local checkpoints dir that Inspect must not adopt.

    An existing entry at ``path`` must be a directory, not a link, and on
    POSIX owned by the current user; anything else raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`. A missing dir, or
    one on another filesystem, passes.
    """
    if not is_local_path(path):
        return
    try:
        directory = Directory(path)
    except FileNotFoundError:
        return
    directory.close()
    if os.name == "posix" and directory.stat.st_uid != os.geteuid():
        raise UnsafePathError(
            f"Refusing to use {directory.path}: it is owned by another user."
        )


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
