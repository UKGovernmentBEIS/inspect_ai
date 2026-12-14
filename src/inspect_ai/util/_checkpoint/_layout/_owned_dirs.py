"""Local checkpoint directories created by this process.

The eval checkpoints dir (``<log-base>.checkpoints/``) and each sample
checkpoints dir in it have predictable names, so they are created
exclusively and their identity (device and inode) is recorded here. A
directory that already exists at one of those names is used only when its
identity is recorded, that is, when this process created it: a sample
retry, a requeue, or hydration after the retry startup copy. Anything else
there (a link, a file, or a directory this process did not create) raises
:class:`UnsafePathError`.

Re-runs in a new process (eval-set resume, ``eval-retry``) write a new log
whose checkpoints dir does not exist yet: ``TaskLogger`` moves the log name
past an existing one. They only read the prior attempt's dir.

Remote paths (S3 and other object stores) have no directories; the
create functions are no-ops for them.
"""

from __future__ import annotations

import os
import threading
from contextlib import suppress

import anyio.to_thread

from inspect_ai._util.nofollow import Directory, UnsafePathError

from .._async_fs import is_local_path

_owned: set[tuple[int, int]] = set()
_lock = threading.Lock()
"""Guards ``_owned`` across creating a directory and recording it.

Concurrent samples create the same eval checkpoints dir from worker
threads; without the lock, one could find the dir another just created
before it is recorded, and refuse it."""


async def create_eval_dir(path: str, *, exclusive: bool) -> None:
    """Create the eval checkpoints dir ``path``, a plain local path.

    Missing parents are created, following links. With ``exclusive``, an
    existing entry at ``path`` raises :class:`UnsafePathError`; otherwise an
    existing directory this process created is accepted.
    """
    if not is_local_path(path):
        return
    await anyio.to_thread.run_sync(_create_eval_dir, path, exclusive)


async def create_sample_dir(eval_dir: str, name: str, *, exclusive: bool) -> None:
    """Create the sample checkpoints dir ``name`` in ``eval_dir``.

    ``eval_dir`` must be a directory this process created. The sample dir
    is created through a handle to it, so a link swapped in at
    ``eval_dir`` cannot redirect the new directory. ``exclusive`` is as
    for :func:`create_eval_dir`.
    """
    if not is_local_path(eval_dir):
        return
    await anyio.to_thread.run_sync(_create_sample_dir, eval_dir, name, exclusive)


def open_owned_dir(path: str) -> Directory:
    """Open the local directory ``path`` and check that this process created it."""
    directory = Directory(path)
    if _identity(directory) not in _owned:
        directory.close()
        raise UnsafePathError(
            f"Refusing to use {path}: it was not created by this evaluation."
        )
    return directory


def forget_tree(path: str) -> None:
    """Drop the record of the local dir ``path`` and the dirs directly in it.

    Only eval and sample checkpoints dirs are recorded, so one level covers
    an eval dir's sample dirs. Called before the tree is deleted, so a new
    directory that reuses a deleted one's inode is not taken for it.
    """
    entries: list[os.stat_result] = []
    with suppress(OSError):
        entries.append(os.lstat(path))
        with os.scandir(path) as children:
            entries.extend(child.stat(follow_symlinks=False) for child in children)
    with _lock:
        for st in entries:
            _owned.discard((st.st_dev, st.st_ino))


def _create_eval_dir(path: str, exclusive: bool) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _lock:
        try:
            os.mkdir(path)
        except FileExistsError:
            if exclusive:
                raise _exists(path) from None
            open_owned_dir(path).close()
            return
        with Directory(path) as directory:
            _owned.add(_identity(directory))


def _create_sample_dir(eval_dir: str, name: str, exclusive: bool) -> None:
    with _lock, open_owned_dir(eval_dir) as parent:
        try:
            parent.mkdir(name)
        except FileExistsError:
            if exclusive:
                raise _exists(f"{eval_dir}/{name}") from None
            with parent.subdir(name) as directory:
                if _identity(directory) not in _owned:
                    raise UnsafePathError(
                        f"Refusing to use {eval_dir}/{name}: it was not created "
                        "by this evaluation."
                    ) from None
            return
        with parent.subdir(name) as directory:
            _owned.add(_identity(directory))


def _identity(directory: Directory) -> tuple[int, int]:
    return (directory.stat.st_dev, directory.stat.st_ino)


def _exists(path: str) -> UnsafePathError:
    return UnsafePathError(
        f"Refusing to use {path}: it already exists, and checkpoints are only "
        "written to a directory this evaluation creates."
    )
