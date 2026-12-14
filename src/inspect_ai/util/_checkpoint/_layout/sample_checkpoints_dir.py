"""Sample checkpoints dir contents.

Each ``(sample, epoch[, retry])`` attempt gets its own sample
checkpoints dir under the eval checkpoints dir. The dir holds:

- ``ckpt-NNNNN.json`` — one plaintext checkpoint file per fired
  checkpoint; the index into the host + sandbox restic repos.
- ``restic/`` — restic state subdir, containing
  ``restic-config.json`` (per-sample restic password),
  ``host/`` (host restic repo), and
  ``sandboxes/<name>/`` (per-sandbox restic repos).
- ``context/`` — restic backup source (host context JSON files).

The optional ``_<retry>`` suffix on the dir name is omitted until
``ActiveSample`` exposes the attempt index — see the TODO at the
``Checkpointer.__aenter__`` identity capture.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
from logging import getLogger
from pathlib import Path
from typing import TypeVar

import anyio.to_thread
from pydantic import BaseModel, ValidationError

from inspect_ai._util.asyncfiles import get_async_filesystem, is_s3_filename
from inspect_ai._util.file import local_path
from inspect_ai._util.nofollow import Directory, UnsafePathError, is_link

from .._async_fs import is_local_path, read_bytes, write_bytes
from ._owned_dirs import create_eval_dir, create_sample_dir, forget_tree
from ._paths import sample_dir_segment
from .schemas import Checkpoint, ResticConfig
from .staging_dir import clear_sample_staging_dir, restic_config_path

logger = getLogger(__name__)

_M = TypeVar("_M", bound=BaseModel)


_CHECKPOINT_FILE_RE = re.compile(r"ckpt-([0-9]+)\.json")


def checkpoint_file_id(name: str) -> int | None:
    """The id of a ``ckpt-NNNNN.json`` file name, or ``None`` for any other name.

    The one predicate for "is this a checkpoint file" — the copy, the
    delete, host egress, hydrate's validation, and the id scan all use it.
    Only the exact form ``write_checkpoint_file`` emits is accepted: ASCII
    digits, zero-padded to at least five, so that ``checkpoint_file_name``
    round-trips the id back to ``name``. ``ckpt-1.json`` and
    ``ckpt-000001.json`` both parse as an int but are not checkpoint
    files; a listing (an object store yields key names verbatim) cannot
    smuggle in a second name for the same id.
    """
    match = _CHECKPOINT_FILE_RE.fullmatch(name)
    if match is None:
        return None
    checkpoint_id = int(match.group(1))
    return checkpoint_id if checkpoint_file_name(checkpoint_id) == name else None


def checkpoint_file_name(checkpoint_id: int) -> str:
    """The ``ckpt-NNNNN.json`` file name for ``checkpoint_id``."""
    return f"ckpt-{checkpoint_id:05d}.json"


def sample_dir_name(sample_id: int | str, epoch: int) -> str:
    """The name of a sample's checkpoints dir within its eval checkpoints dir.

    The sample id is dataset-supplied; ``sample_dir_segment`` reduces it
    to one safe path component so an id containing ``/`` or ``..`` cannot
    relocate the per-sample tree out of the eval checkpoints dir.
    """
    return f"{sample_dir_segment(sample_id)}__{epoch}"


def sample_checkpoints_dir(eval_dir: str, sample_id: int | str, epoch: int) -> str:
    """Return the per-sample checkpoints dir path (no FS side effects).

    A local ``eval_dir`` (a plain path or ``file://`` URI) is resolved to a
    plain path before the sample dir name is joined onto it, so the path
    used is the one ``sample_dir_segment`` validated: a ``%`` in a sample id
    is never percent-decoded.
    """
    base = eval_dir if is_s3_filename(eval_dir) else local_path(eval_dir)
    return f"{base}/{sample_dir_name(sample_id, epoch)}"


async def ensure_sample_checkpoints_dir(
    eval_dir: str, sample_id: int | str, epoch: int
) -> str:
    """Create and return the sample checkpoints dir path.

    On a local filesystem the eval checkpoints dir and the sample dir are
    created if absent. An existing one is used only if this process
    created it (a sample retry, or hydration after the retry startup
    copy); anything else there raises ``UnsafePathError`` (see
    ``_owned_dirs``). Object stores have no directories, so nothing is
    created there.
    """
    sample_dir = sample_checkpoints_dir(eval_dir, sample_id, epoch)
    if is_local_path(eval_dir):
        base = local_path(eval_dir)
        await create_eval_dir(base, exclusive=False)
        await create_sample_dir(
            base, sample_dir_name(sample_id, epoch), exclusive=False
        )
    return sample_dir


async def ensure_restic_config(sample_root: str) -> ResticConfig:
    """Ensure ``<sample_root>/restic/restic-config.json`` exists; return its contents.

    Mints a fresh restic password and writes the file on first call.
    Subsequent calls read and return the existing file. Idempotent
    across concurrent samples (different sample roots) — there is no
    cross-sample race.

    Also ensures the ``restic/`` subdir exists, since restic-config.json
    is the first file written into it.
    """
    path = restic_config_path(sample_root)
    try:
        return await _load_model_json(path, ResticConfig)
    except FileNotFoundError:
        pass
    config = ResticConfig(restic_password=secrets.token_urlsafe(32))
    await _write_model_json(path, config)
    return config


async def _read_restic_config(sample_root: str) -> ResticConfig:
    """Read ``<sample_root>/restic/restic-config.json``. Caller must have ensured it exists."""
    return await _load_model_json(restic_config_path(sample_root), ResticConfig)


async def scan_latest_committed_id(sample_checkpoints_dir: str) -> int | None:
    """Return the highest checkpoint id whose checkpoint file parses cleanly.

    See :func:`scan_latest_committed_checkpoint` for the commit-point contract.
    """
    checkpoint = await scan_latest_committed_checkpoint(sample_checkpoints_dir)
    return checkpoint.checkpoint_id if checkpoint is not None else None


async def scan_latest_committed_checkpoint(
    sample_checkpoints_dir: str,
) -> Checkpoint | None:
    """Return the highest checkpoint whose checkpoint file parses cleanly.

    Walks ``ckpt-NNNNN.json`` files in the sample dir from highest N
    to lowest; the first whose contents validate as a
    :class:`Checkpoint` is the commit point. A torn-write checkpoint
    file is silently skipped. Returns ``None`` if no checkpoint file
    exists or none parses — the dir holds nothing committed, and a
    sample resolving against it runs fresh (with a warning when files
    were present).
    """
    ids = await _list_checkpoint_ids(sample_checkpoints_dir)
    for n in sorted(ids, reverse=True):
        try:
            checkpoint = await _read_checkpoint_file(sample_checkpoints_dir, n)
        except FileNotFoundError:
            # Preserve latest-only scanning's tolerance for a concurrent delete.
            continue
        if checkpoint is not None:
            return checkpoint
    if ids:
        # checkpoint files present but none parse: callers treat the dir
        # as holding nothing committed, and that should not pass silently
        # — a torn write of the only checkpoint file is the likeliest cause
        logger.warning(
            f"Checkpoint files exist in {sample_checkpoints_dir} but none "
            "parse as a valid checkpoint; treating the dir as holding no "
            "committed checkpoint."
        )
    return None


async def scan_committed_checkpoints(sample_checkpoints_dir: str) -> list[Checkpoint]:
    """Return every checkpoint whose file parses cleanly, in ascending id order.

    Same commit-point contract as :func:`scan_latest_committed_checkpoint`
    (a torn-write file is silently skipped); the last element is that
    function's result when files remain available during both scans.
    Unlike the latest-only scan, a listed file disappearing is an error.
    Resume uses the full list to decide which strategy
    snapshots are acknowledged by a committed checkpoint — and deletes
    the rest — so a file that cannot be *read* fails the scan rather
    than passing as absent (see :func:`_read_checkpoint_file`).
    """
    ids = await _list_checkpoint_ids(sample_checkpoints_dir)
    committed: list[Checkpoint] = []
    for n in sorted(ids):
        checkpoint = await _read_checkpoint_file(sample_checkpoints_dir, n)
        if checkpoint is not None:
            committed.append(checkpoint)
    return committed


async def _read_checkpoint_file(
    sample_checkpoints_dir: str, n: int
) -> Checkpoint | None:
    """Read ``ckpt-NNNNN.json``; ``None`` if its contents don't validate.

    Only a parse/validation failure is the torn-write case the commit
    point contract skips. An I/O error (a throttled or reset remote GET)
    propagates: treating an unreadable file as absent would present a
    committed checkpoint as uncommitted to callers that act on the
    result — orphan discard would delete its snapshot, the next fire
    would reuse its id and overwrite it.
    """
    raw = await read_bytes(f"{sample_checkpoints_dir}/{checkpoint_file_name(n)}")
    try:
        return Checkpoint.model_validate_json(raw)
    except ValidationError:
        return None


async def delete_sample_checkpoints_dir(
    eval_dir: str, sample_id: int | str, epoch: int, *, log_location: str
) -> None:
    """Delete a sample's checkpoints dir and its staging dir (idempotent).

    Used when a sample runs fresh in an attempt whose dir for it is not
    empty: an invalidated prior's copied checkpoints, or repos from an
    attempt that never committed a checkpoint file. Checkpoint files go
    first, newest first: they are the dir's commit point, so an
    interrupted delete leaves at most an older checkpoint behind. The
    host-local staging dir a remote destination stages through is
    cleared too, so fresh provisioning starts from nothing on both sides.
    """
    await clear_sample_staging_dir(log_location, sample_id, epoch)
    await _delete_tree_checkpoints_first(
        sample_checkpoints_dir(eval_dir, sample_id, epoch)
    )


async def delete_eval_checkpoints_dir(eval_dir: str) -> None:
    """Delete an eval checkpoints dir and every sample dir in it (idempotent).

    Checkpoint files go first, as in :func:`delete_sample_checkpoints_dir`.
    Host-local staging dirs are not cleared.
    """
    await _delete_tree_checkpoints_first(eval_dir)


async def _delete_tree_checkpoints_first(target: str) -> None:
    """Delete ``target`` and everything under it; a missing dir is a no-op.

    Checkpoint files (matched by base name at any depth) go first, newest
    first: they are the commit point, so an interrupted delete leaves at
    most an older checkpoint behind. A local ``target`` that is a link or
    not a directory raises ``UnsafePathError``; links inside it are
    removed, not followed.
    """
    if not is_s3_filename(target):

        def rmtree_checkpoints_first() -> None:
            root = Path(local_path(target))
            st = os.lstat(root)
            if is_link(st) or not stat.S_ISDIR(st.st_mode):
                raise UnsafePathError(
                    f"Refusing to delete {root}: it is a link or not a directory."
                )
            forget_tree(str(root))
            for checkpoint_file in sorted(
                (f for f in root.rglob("ckpt-*.json") if f.is_file()),
                key=lambda f: checkpoint_file_id(f.name) or 0,
                reverse=True,
            ):
                checkpoint_file.unlink(missing_ok=True)
            shutil.rmtree(root)

        try:
            await anyio.to_thread.run_sync(rmtree_checkpoints_first)
        except FileNotFoundError:
            pass
        return
    async_fs = get_async_filesystem()
    # collect first: deleting while iterating a paginated S3 listing is
    # undefined
    try:
        files = [uri async for uri in async_fs.iter_files(target, recursive=True)]
    except FileNotFoundError:
        files = []
    # checkpoint files first, newest first
    files.sort(
        key=lambda uri: (
            checkpoint_file_id(uri.rsplit("/", 1)[-1]) is None,
            -(checkpoint_file_id(uri.rsplit("/", 1)[-1]) or 0),
        )
    )
    for uri in files:
        await async_fs.delete_file(uri)


async def write_checkpoint_file(
    *,
    sample_checkpoints_dir: str,
    checkpoint: Checkpoint,
) -> str:
    """Write ``ckpt-NNNNN.json`` for this checkpoint. Returns the path.

    Need not be atomic. Per ``checkpointing-working.md`` §4d, the
    commit point is "checkpoint file that parses": resume globs
    ``ckpt-*.json``, parse-and-skips torn / missing entries, and falls
    back to the prior parseable checkpoint file. A mid-write crash
    costs at most one checkpoint's progress — same as crashing before
    the file starts. A local file is written through a temporary file
    and a rename, without following links (see ``write_bytes``).
    """
    path = f"{sample_checkpoints_dir}/{checkpoint_file_name(checkpoint.checkpoint_id)}"
    await _write_model_json(path, checkpoint)
    return path


async def _list_checkpoint_ids(sample_dir: str) -> list[int]:
    """Return every checkpoint id present as ``ckpt-NNNNN.json`` in ``sample_dir``.

    Unsorted. Names that are not checkpoint file names are skipped. A
    missing dir yields nothing, so no existence pre-check is needed — S3
    has no real directories, and ``AsyncFilesystem.exists(prefix)``
    returns False for an S3 dir prefix even when files exist under it. A
    local dir is listed with its links (see ``_local_names``).
    """
    if is_local_path(sample_dir):
        names = await anyio.to_thread.run_sync(_local_names, local_path(sample_dir))
    else:
        names = []
        try:
            async for uri in get_async_filesystem().iter_files(
                sample_dir, pattern="ckpt-*.json"
            ):
                names.append(uri.rsplit("/", 1)[-1])
        except FileNotFoundError:
            pass
    ids: list[int] = []
    for name in names:
        checkpoint_id = checkpoint_file_id(name)
        if checkpoint_id is not None:
            ids.append(checkpoint_id)
    return ids


def _local_names(path: str) -> list[str]:
    """Entry names in a local dir (missing → []); a link at ``path`` raises.

    Every entry is named, links included, so a link at a checkpoint file
    name is refused when it is read rather than skipped.
    """
    try:
        with Directory(path):
            return os.listdir(path)
    except FileNotFoundError:
        return []


async def _load_model_json(path: str, model_cls: type[_M]) -> _M:
    """Load a pydantic model from a JSON file, without following a local link."""
    raw = await read_bytes(path)
    return model_cls.model_validate_json(raw)


async def _write_model_json(path: str, model: BaseModel) -> None:
    """Write a pydantic model to a JSON file via ``AsyncFilesystem``.

    Pretty-printed (``indent=2``). ``exclude_none`` keeps opt-in fields
    (e.g. ``SnapshotDetails.files``) out of the file when unset — no
    other field is ever ``None``. A local file is written without
    following links (see ``write_bytes``).
    """
    await write_bytes(path, model.model_dump_json(indent=2, exclude_none=True).encode())
