"""Async filesystem helpers local to the checkpointing subsystem.

Bridges to the project-wide :class:`AsyncFilesystem` for ops that
class doesn't yet expose. Kept here (rather than promoted to
``inspect_ai._util.asyncfiles``) until the S3 enablement step settles
the broader API.
"""

from __future__ import annotations

import os

import anyio.to_thread

from inspect_ai._util.asyncfiles import get_async_filesystem, is_s3_filename
from inspect_ai._util.file import filesystem, local_path
from inspect_ai._util.nofollow import Directory, ensure_dir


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


async def read_bytes(path: str) -> bytes:
    """Read a checkpoint file, without following a link if it is local.

    A local file is opened through a handle to its directory: a link at
    the file or the directory, or anything but a regular file, raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`. A missing file
    raises ``FileNotFoundError`` on every backend.
    """
    if not is_local_path(path):
        return await get_async_filesystem().read_file(path)
    return await anyio.to_thread.run_sync(_read_local, local_path(path))


async def write_bytes(path: str, data: bytes) -> None:
    """Write a checkpoint file, without following a link if it is local.

    A local file is written to a temporary file in its directory and
    renamed into place, so a link at the name is replaced. A missing
    directory is created; a link at the directory raises
    :class:`~inspect_ai._util.nofollow.UnsafePathError`.
    """
    if not is_local_path(path):
        await get_async_filesystem().write_file(path, data)
        return
    await anyio.to_thread.run_sync(_write_local, local_path(path), data)


def _read_local(path: str) -> bytes:
    parent, name = os.path.split(path)
    with Directory(parent or ".") as directory, directory.open_file(name) as f:
        return f.read()


def _write_local(path: str, data: bytes) -> None:
    parent, name = os.path.split(path)
    if parent:
        ensure_dir(parent)
    with Directory(parent or ".") as directory:
        directory.write_file(name, data)
