"""Async filesystem helpers local to the checkpointing subsystem.

Bridges to the project-wide :class:`AsyncFilesystem` for ops that
class doesn't yet expose. Kept here (rather than promoted to
``inspect_ai._util.asyncfiles``) until the S3 enablement step settles
the broader API.
"""

from __future__ import annotations

import os
from contextlib import ExitStack, suppress

import anyio.to_thread

from inspect_ai._util.asyncfiles import get_async_filesystem, is_s3_filename
from inspect_ai._util.file import filesystem, local_path
from inspect_ai._util.nofollow import Directory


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

    Local checkpoint paths are used with native file operations, which do
    not resolve a ``local://`` URI or expand a leading ``~``.

    Raises:
        ValueError: ``path`` is a ``local://`` URI or starts with ``~``.
    """
    if is_s3_filename(path) or not filesystem(path).is_local():
        return False
    if path.startswith(("local://", "~")):
        raise ValueError(
            f"Checkpoint location {path} is not supported: use a plain path "
            "without a leading '~', or a file:// URI."
        )
    return True


def open_sample_dir(sample_dir: str) -> Directory:
    """Open a local sample checkpoints dir, refusing a link at it or its eval dir.

    ``sample_dir`` is a plain path or ``file://`` URI whose parent is the
    eval checkpoints dir (or a staging dir's). Each of the two is checked
    without following a link: a link, or anything but a directory, raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`. Links above the
    eval checkpoints dir (in the log dir path) are followed. The caller
    closes the result.
    """
    parent, name = os.path.split(local_path(sample_dir))
    with Directory(parent or ".") as eval_dir:
        return eval_dir.subdir(name)


async def read_bytes(sample_dir: str, rel: str) -> bytes:
    """Read the file ``rel`` (``/``-separated) in a sample checkpoints dir.

    A local file is opened from the eval checkpoints dir down without
    following links (see :func:`open_sample_dir`): a link at any of those
    directories or at the file, or anything but a regular file, raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`. A missing file
    raises ``FileNotFoundError`` on every backend.
    """
    if not is_local_path(sample_dir):
        return await get_async_filesystem().read_file(f"{sample_dir}/{rel}")
    return await anyio.to_thread.run_sync(_read_local, sample_dir, rel)


async def write_bytes(sample_dir: str, rel: str, data: bytes) -> None:
    """Write the file ``rel`` (``/``-separated) in a sample checkpoints dir.

    A local file is written to a temporary file in its directory and
    renamed into place, so a link at the name is replaced. Directories are
    reached as in :func:`read_bytes`, and a missing one below the sample
    dir is created; a link at any of them raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`.
    """
    if not is_local_path(sample_dir):
        await get_async_filesystem().write_file(f"{sample_dir}/{rel}", data)
        return
    await anyio.to_thread.run_sync(_write_local, sample_dir, rel, data)


def _read_local(sample_dir: str, rel: str) -> bytes:
    with open_sample_dir(sample_dir) as directory, directory.open_file(rel) as f:
        return f.read()


def _write_local(sample_dir: str, rel: str, data: bytes) -> None:
    *dirs, name = rel.split("/")
    with ExitStack() as stack:
        directory = stack.enter_context(open_sample_dir(sample_dir))
        for part in dirs:
            with suppress(FileExistsError):
                directory.mkdir(part)
            directory = stack.enter_context(directory.subdir(part))
        directory.write_file(name, data)
