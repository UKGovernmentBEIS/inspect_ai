"""Atomic file writing utilities for local filesystem durability.

This module provides utilities for writing files atomically on the local
filesystem to prevent corruption from disk-full errors, process
interruptions, or system crashes.

The atomic write pattern implemented here:

1. Write data to a temporary file in the same directory as the target.
2. Flush and fsync the temporary file to ensure data reaches disk.
3. Atomically rename/replace the temporary file to the final location.
4. Clean up the temporary file in case of any errors.

This approach ensures the target file is never left in a partially
written or corrupted state.

Known trade-offs (accepted):

- Transient 2x disk usage: the temp file and the old target coexist until
  the rename, so a write needs free space for a full extra copy. On a
  nearly-full disk the write fails earlier (ENOSPC on the temp file) but
  the previous valid target survives — which is the point of the pattern.
- Windows reader contention: ``os.replace()`` needs DELETE access on the
  target, which Windows denies while another process holds the file open
  without ``FILE_SHARE_DELETE`` (Python's ``open()`` does not request it).
  A viewer reading a log mid-flush can therefore cause ``PermissionError``
  where the previous truncate-in-place write would have succeeded. The
  failed write leaves the previous valid log intact and the temp file is
  cleaned up; this module raises the error as-is, and the log recorders
  handle it by skipping intermediate snapshot flushes (with a warning —
  the next flush retries naturally) while final writes still fail the
  task.

Scope: local filesystem only. Remote stores (S3, Azure, GCS) already
provide atomic uploads at the provider level (S3 ``PutObject``, Azure
Blob upload, GCS upload), and inspect_ai consolidates remote I/O on
:class:`~inspect_ai._util.asyncfiles.AsyncFilesystem` for proper async
semantics. Callers should gate calls to :func:`atomic_write` on
``filesystem(path).is_local()`` and route remote writes through
``AsyncFilesystem`` instead.

Related helper: :func:`inspect_ai._util.file.write_atomic_text` provides
the same rename-based atomicity for a *text* writer callback. This module
is the binary counterpart, adding what the log recorders need that the
text helper does not: a streaming context manager (so a temp file can be
``shutil.copyfileobj``'d in), one-shot ``bytes``, mode preservation, an
``fsync`` toggle, and ``O_EXCL`` temp creation. The two are kept separate
deliberately; they could be unified later if the extra features are wanted
on the text path too.
"""

import os
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator, cast

from inspect_ai._util.file import filesystem
from inspect_ai._util.nofollow import Directory, UnsafePathError, is_link

_TEMP_PREFIX = ".inspect_tmp_"
_TEMP_SUFFIX = ".writing"
_TEMP_TRIES = 100

# Windows has only a read-only bit, so a rewrite does not keep the mode there.
_KEEPS_MODE = sys.platform != "win32"


def _create_local_tempfile(target_dir: str, mode: int = 0o666) -> tuple[int, str]:
    """Create a unique temp file in ``target_dir`` with ``mode`` (default ``0o666``).

    The kernel applies the current process umask atomically at creation
    (``mode & ~umask``), so the resulting permission bits match what
    ``open(..., "wb")`` would have produced — without the process-global
    ``os.umask(0); os.umask(prev)`` dance, which is not thread-safe.

    Uses ``O_EXCL`` for race-safe creation and ``secrets.token_urlsafe``
    for collision-resistant random names; retries on the astronomically
    unlikely collision.

    Returns:
        ``(fd, path)`` — file descriptor and absolute temp path.

    Raises:
        OSError: If no unique name can be created (typically because the
            target directory is unwritable, in which case the first
            ``os.open`` call raises and propagates without retry).
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY  # Windows: prevent CRLF translation
    for _ in range(_TEMP_TRIES):
        name = f"{_TEMP_PREFIX}{secrets.token_urlsafe(8)}{_TEMP_SUFFIX}"
        temp_path = os.path.join(target_dir, name)
        try:
            return os.open(temp_path, flags, mode), temp_path
        except FileExistsError:
            continue
    raise OSError(f"Could not create unique temp file in {target_dir!r}")


class LinkRefusedError(UnsafePathError):
    """A write was refused because a symbolic link is at its path."""


def link_refused(path: str) -> LinkRefusedError:
    """The error for a symbolic link at a path Inspect writes."""
    return LinkRefusedError(f"{path} is a symbolic link.")


@contextmanager
def write_in_place(path: str, *, make_parents: bool = True) -> Iterator[BinaryIO]:
    """Open a local file for writing as a plain open does, refusing a link.

    For files that are overwritten in place and not replaced: an existing
    file keeps its owner, group, mode and ACL, and the write is not atomic.
    A symbolic link at ``path`` is refused by the open itself
    (``O_NOFOLLOW``), so no link made before the open is written through.

    Python has no such open on Windows, and a check before a plain open
    would not stop a link made after the check. There the file is opened
    with a plain open, which follows a link at ``path``.

    Args:
        path: Absolute local path of the file.
        make_parents: Create missing parent directories.

    Raises:
        LinkRefusedError: ``path`` is a symbolic link (not on Windows).
    """
    if make_parents:
        os.makedirs(Path(path).parent, exist_ok=True)
    if not hasattr(os, "O_NOFOLLOW"):
        with open(path, "wb") as f:
            yield f
        return

    # the flags of a plain open for writing, and no link followed at the name
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o666)
    except OSError as ex:
        # the check after the failed open only chooses the message
        if os.path.islink(path):
            raise link_refused(path) from ex
        raise
    with os.fdopen(fd, "wb") as f:
        yield cast(BinaryIO, f)


@contextmanager
def atomic_write(
    target_path: str,
    fsync: bool = True,
    *,
    mode: int | None = None,
    make_parents: bool = True,
) -> Iterator[BinaryIO]:
    """Context manager for atomic local-file writes with durability guarantees.

    Implements the write-to-temporary-then-atomic-move pattern to prevent
    corruption from disk-full errors, interruptions, or crashes. The
    temporary file is created in the same directory as the target so both
    are on the same filesystem, which is required for ``os.replace()`` to
    be atomic.

    Args:
        target_path: Final destination path. Must be local; remote paths
            (``s3://``, ``gs://``, etc.) raise ``ValueError``. Use
            :class:`~inspect_ai._util.asyncfiles.AsyncFilesystem` for
            remote writes.
        fsync: Whether to ``fsync()`` the temp file before renaming.
        mode: Permission bits to create the file with (capped by the umask),
            in place of the umask default or an existing target's mode.
        make_parents: Whether to create missing parent directories. When
            ``False``, a missing parent raises ``FileNotFoundError``.

    Yields:
        A binary file handle (opened ``"wb"``). Writes go to the temporary
        file; the move to ``target_path`` happens on successful exit.

    Raises:
        ValueError: If ``target_path`` does not resolve to a local
            filesystem.
        LinkRefusedError: If ``target_path`` is a symbolic link.
        OSError: If the temp write or the atomic rename fails.

    Example:
        ```python
        with atomic_write("logs/eval.json") as f:
            f.write(json_bytes)
        # File appears atomically at logs/eval.json
        ```

    Implementation:
        - A unique temp file is created in the target's directory via
          :func:`_create_local_tempfile` (``os.open`` with
          ``O_CREAT | O_EXCL`` and a ``.inspect_tmp_*.writing`` name).
        - The handle is yielded to the caller for writes.
        - On normal exit: ``fsync()`` (when ``fsync=True``) is followed
          by ``os.replace()`` — atomic on POSIX (``rename()``) and on
          Windows (``MoveFileEx`` with ``MOVEFILE_REPLACE_EXISTING``) —
          and, on POSIX, the parent directory is ``fsync``'d so the rename
          itself is crash-durable.
        - A symbolic link at ``target_path`` is never written through, so
          the write stays in the directory ``target_path`` names. The write
          is refused: data read from ``target_path``, as when a log is read
          and written back, would otherwise be put in a new file that could
          be readable more widely than the linked file. The link is looked
          for by name when the write starts: one made after that is
          replaced, and one removed after the data was read is not
          detected. A link at a parent directory is followed.
        - On any exception (including ``KeyboardInterrupt``), the temp file
          is unlinked and the exception re-raised; the target is untouched.
          (CPython delivers ``KeyboardInterrupt`` to the main thread only,
          so when this runs in a worker thread — as the log recorders do —
          a Ctrl-C instead cancels the awaiting coroutine, which waits for
          the thread; the write completes and ``os.replace`` consumes the
          temp file.)
    """
    fs = filesystem(target_path)
    if not fs.is_local():
        raise ValueError(
            f"atomic_write only supports local paths; got {target_path!r}. "
            "Use AsyncFilesystem.write_file_streaming for remote stores."
        )

    # The target is never resolved: os.replace() swaps the directory entry,
    # so a link made at the target after the check below is replaced and not
    # written through. The temp file is created in the target's directory, on
    # the same filesystem, so the rename is atomic.
    target_dir = str(Path(target_path).parent)

    # Match fsspec's LocalFileSystem.open behaviour: auto-create missing
    # parent directories.
    if make_parents:
        os.makedirs(target_dir, exist_ok=True)

    # The name is looked at once, for the refusal and for the mode. A link
    # made after this is not refused: the rename below replaces it.
    try:
        entry = os.lstat(target_path)
    except FileNotFoundError:
        entry = None
    if entry is not None and stat.S_ISLNK(entry.st_mode):
        raise link_refused(target_path)

    # A rewrite keeps the mode of the entry it replaces (the umask default
    # would otherwise reset the file's previous permissions). For new targets
    # the umask default is what `open(..., "wb")` would have produced via the
    # previous fsspec local path.
    target_mode_existing: int | None = None
    if mode is None and _KEEPS_MODE and entry is not None:
        # permission bits only: the new file is not setuid, setgid or sticky
        target_mode_existing = entry.st_mode & 0o777

    # The temp file is created with the mode it is to have, so the data is
    # never readable more widely than that, and the kernel applies the current
    # process umask atomically at creation — no thread-unsafe
    # `os.umask(0); os.umask(prev)` mutation. What the umask removes from an
    # existing mode is restored once the data is written.
    if target_mode_existing is not None:
        create_mode = target_mode_existing
    else:
        create_mode = 0o666 if mode is None else mode
    fd, temp_path = _create_local_tempfile(target_dir, create_mode)

    try:
        with os.fdopen(fd, "wb") as tmp_file:
            yield cast(BinaryIO, tmp_file)

            tmp_file.flush()
            if fsync:
                os.fsync(tmp_file.fileno())

            # Restore what the umask removed from the existing mode, now that
            # the data is in the file: on the open file, since the temp name
            # could by now be a link.
            if target_mode_existing is not None:
                os.fchmod(fd, target_mode_existing)

        # Atomic rename: POSIX rename() / Windows MoveFileEx.
        os.replace(temp_path, target_path)

        # Durability: fsync the parent directory so the rename survives a
        # crash/power-loss right after os.replace (POSIX allows the new
        # directory entry to be lost otherwise, even though the file data
        # was fsync'd). Opening a directory fd is POSIX-only; on Windows
        # os.open of a directory fails, so skip it there.
        if fsync and hasattr(os, "O_DIRECTORY"):
            dir_fd = os.open(target_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    except BaseException:
        # Clean up temp file on any error, including KeyboardInterrupt —
        # eval runs are Ctrl-C'd often, and leaked .inspect_tmp_* files
        # would otherwise accumulate in users' log dirs. Re-raise so the
        # interrupt still propagates; the target is left untouched.
        try:
            os.unlink(temp_path)
        except OSError:
            pass  # Temp file may not exist if the error was very early.
        raise


def atomic_write_bytes(
    target_path: str,
    data: bytes,
    fsync: bool = True,
    *,
    mode: int | None = None,
    make_parents: bool = True,
) -> None:
    """Atomically write bytes to a local file.

    Convenience wrapper around :func:`atomic_write` for single-shot
    writes.

    Args:
        target_path: Local destination path. Remote paths raise
            ``ValueError`` (see :func:`atomic_write`).
        data: Bytes to write.
        fsync: Whether to ``fsync()`` before renaming.
        mode: As for :func:`atomic_write`.
        make_parents: As for :func:`atomic_write`.

    Raises:
        ValueError: If ``target_path`` does not resolve to a local
            filesystem.

    Example:
        ```python
        atomic_write_bytes("logs/eval.json", json_bytes)
        ```
    """
    with atomic_write(
        target_path, fsync=fsync, mode=mode, make_parents=make_parents
    ) as f:
        f.write(data)


@contextmanager
def atomic_write_in_directory(
    directory: Directory,
    name: str,
    fsync: bool = True,
) -> Iterator[BinaryIO]:
    """Atomically replace ``name`` in ``directory``, following no link.

    The :class:`~inspect_ai._util.nofollow.Directory` counterpart of
    :func:`atomic_write`: the temporary file is created in, and renamed
    within, the directory as opened, so a link at ``name`` or a directory
    swapped after it was opened cannot redirect the write. Mode
    preservation and ``fsync`` handling match :func:`atomic_write`; the
    directory itself is flushed through
    :meth:`~inspect_ai._util.nofollow.Directory.sync`.

    Unlike :meth:`inspect_ai._util.nofollow.Directory.write_file`, which
    replaces a link at ``name``, a link there is refused, for the reason
    given in :func:`atomic_write`: data read from ``name`` must not land in
    a new file that could be readable more widely than the linked file.

    Args:
        directory: The opened directory holding ``name``.
        name: Single-component entry name to replace.
        fsync: Whether to ``fsync()`` the temp file and the directory.

    Yields:
        A binary file handle (opened ``"wb"``) for the temporary file.

    Raises:
        LinkRefusedError: If ``name`` is a symbolic link.
        UnsafePathError: If ``name`` is not a regular file.
    """
    if name in ("", ".", "..") or "/" in name or os.sep in name or "\x00" in name:
        raise ValueError(f"Invalid file name: {name!r}")
    try:
        entry: os.stat_result | None = directory.lstat(name)
    except FileNotFoundError:
        entry = None
    if entry is not None and is_link(entry):
        raise link_refused(str(directory.path / name))
    if entry is not None and not stat.S_ISREG(entry.st_mode):
        raise UnsafePathError(
            f"Refusing to use {directory.path / name}: it is not a regular file."
        )

    existing_mode: int | None = None
    if _KEEPS_MODE and entry is not None:
        existing_mode = entry.st_mode & 0o777
    create_mode = existing_mode if existing_mode is not None else 0o666

    temp: str | None = None
    stream: BinaryIO | None = None
    for _ in range(_TEMP_TRIES):
        candidate = f"{_TEMP_PREFIX}{secrets.token_urlsafe(8)}{_TEMP_SUFFIX}"
        try:
            stream = directory.create_file(candidate, create_mode)
        except FileExistsError:
            continue
        temp = candidate
        break
    if temp is None or stream is None:
        raise OSError(f"Could not create unique temp file in {directory.path!r}")

    try:
        with stream:
            yield stream
            stream.flush()
            if fsync:
                os.fsync(stream.fileno())
            if existing_mode is not None and hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), existing_mode)
        # Refuse a link that appeared while the data was written, rather
        # than replacing it; one made after this check is replaced, never
        # written through, as the rename swaps the entry itself.
        try:
            current: os.stat_result | None = directory.lstat(name)
        except FileNotFoundError:
            current = None
        if current is not None and is_link(current):
            raise link_refused(str(directory.path / name))
        directory.replace(temp, name)
        temp = None
        if fsync:
            directory.sync()
    except BaseException:
        if temp is not None:
            try:
                directory.unlink(temp)
            except OSError:
                pass
        raise


def atomic_write_bytes_in_directory(
    directory: Directory,
    name: str,
    data: bytes,
    fsync: bool = True,
) -> None:
    """Atomically write ``data`` to ``name`` in ``directory``.

    Convenience wrapper around :func:`atomic_write_in_directory`.
    """
    with atomic_write_in_directory(directory, name, fsync=fsync) as f:
        f.write(data)
