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
  task. Writes of the other log directory files try again for a short
  time (``write_log_dir_file``).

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
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator, NamedTuple, cast

from inspect_ai._util.file import filesystem

_TEMP_PREFIX = ".inspect_tmp_"
_TEMP_SUFFIX = ".writing"
_TEMP_TRIES = 100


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


class _Replaced(NamedTuple):
    """What the entry a write replaces passes on to the new file."""

    create_mode: int
    """Mode to create the temp file with; the kernel applies the umask to it."""

    own: os.stat_result | None
    """The entry, when it is the current user's file alone."""


def _replaced(target: str, data_from_target: bool) -> _Replaced:
    """Permissions the entry at ``target`` passes on to the file replacing it.

    The temp file is created no wider than the new file may be, so the data
    is never readable more widely than that, and whoever made the entry can
    narrow the umask default for the new file but not widen it:

    - A regular file limits the mode to its own. When it is the current
      user's alone (their file, with no other hard link) its whole mode and
      its group are then restored (:func:`_keep_own_permissions`); the temp
      file is for its owner only until then, as its group may be another one.
    - A symbolic link gives a file for its owner only when the data may have
      been read through it (``data_from_target``), since the linked file can
      be private by its directory whatever its mode. Otherwise it passes
      nothing on. The link is looked for by name when the write starts, so
      one removed or replaced after the data was read is not detected.
    - Any other entry, and none, passes nothing on.

    Windows has no file owner to compare and only a read-only bit, so nothing
    is passed on there.
    """
    nothing = _Replaced(create_mode=0o666, own=None)
    if not hasattr(os, "geteuid"):
        return nothing
    try:
        entry = os.lstat(target)
    except FileNotFoundError:
        return nothing
    if stat.S_ISLNK(entry.st_mode):
        return _Replaced(create_mode=0o600, own=None) if data_from_target else nothing
    if not stat.S_ISREG(entry.st_mode):
        return nothing
    if entry.st_uid == os.geteuid() and entry.st_nlink == 1:
        return _Replaced(create_mode=entry.st_mode & 0o600, own=entry)
    return _Replaced(create_mode=entry.st_mode & 0o666, own=None)


def _keep_own_permissions(fd: int, own: os.stat_result) -> None:
    """Give the open temp file the whole mode, and the group, of ``own``.

    The temp file was created with the owner bits of that mode, limited by
    the umask, and no others. The permissions are set on the open file, not
    by name: the name could by now be a link. When this user may not give
    the file the group of ``own``, it gets no group bits, since they would
    apply to another group, and for others only the bits that group had,
    since its members are now among them.
    """
    created = os.fstat(fd)
    keep = own.st_mode & 0o777
    if own.st_gid != created.st_gid:
        try:
            os.fchown(fd, -1, own.st_gid)
        except OSError:
            keep &= ~0o077 | ((keep >> 3) & 0o007)
    if keep != created.st_mode & 0o777:
        os.fchmod(fd, keep)


@contextmanager
def atomic_write(
    target_path: str,
    fsync: bool = True,
    *,
    mode: int | None = None,
    make_parents: bool = True,
    data_from_target: bool = True,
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
            in place of the umask default and of anything the entry at the
            target would pass on.
        make_parents: Whether to create missing parent directories. When
            ``False``, a missing parent raises ``FileNotFoundError``.
        data_from_target: Whether the data may have been read from
            ``target_path``, as when a log is read and written back. Pass
            ``False`` for content made without reading it; a symbolic link
            at ``target_path`` then passes nothing on to the new file.

    Yields:
        A binary file handle (opened ``"wb"``). Writes go to the temporary
        file; the move to ``target_path`` happens on successful exit.

    Raises:
        ValueError: If ``target_path`` does not resolve to a local
            filesystem.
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
        - A symbolic link at ``target_path`` is replaced by the file and
          never written through, so the write stays in the directory
          ``target_path`` names. That file is for its owner only unless
          ``mode`` is given or ``data_from_target`` is ``False``
          (:func:`_replaced`). A link at a parent directory is followed.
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
    # so a link at the target is replaced and not written through. The temp
    # file is created in the target's directory, on the same filesystem, so
    # the rename is atomic.
    target_dir = str(Path(target_path).parent)

    # Match fsspec's LocalFileSystem.open behaviour: auto-create missing
    # parent directories.
    if make_parents:
        os.makedirs(target_dir, exist_ok=True)

    # The temp file is created with the mode it is allowed (or ``mode``), so
    # it is never wider than that, and the kernel applies the current process
    # umask atomically at creation — no thread-unsafe
    # `os.umask(0); os.umask(prev)` mutation. For new targets the result is
    # what `open(..., "wb")` would have produced via the previous fsspec
    # local path.
    replaced = (
        _replaced(target_path, data_from_target)
        if mode is None
        else _Replaced(create_mode=mode, own=None)
    )
    fd, temp_path = _create_local_tempfile(target_dir, replaced.create_mode)

    try:
        with os.fdopen(fd, "wb") as tmp_file:
            if replaced.own is not None:
                _keep_own_permissions(fd, replaced.own)

            yield cast(BinaryIO, tmp_file)

            if fsync:
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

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
    data_from_target: bool = True,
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
        data_from_target: As for :func:`atomic_write`.

    Raises:
        ValueError: If ``target_path`` does not resolve to a local
            filesystem.

    Example:
        ```python
        atomic_write_bytes("logs/eval.json", json_bytes)
        ```
    """
    with atomic_write(
        target_path,
        fsync=fsync,
        mode=mode,
        make_parents=make_parents,
        data_from_target=data_from_target,
    ) as f:
        f.write(data)
