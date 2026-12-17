"""Sample staging dir + per-sample subdir paths.

The sample staging dir is the host-local twin of the **sample
checkpoints dir** that exists only when the resolved **sample
checkpoints dir** is remote. Its layout mirrors a local sample
checkpoints dir (``restic/host/``, ``restic/sandboxes/<name>/``,
``restic/restic-config.json``, ``context/``, ``ckpt-*.json``), plus
`.egress-manifest.txt` for host egress bookkeeping. When the
destination is local, no staging dir is created and restic writes
directly into the sample checkpoints dir.

The "sample root" concept — used by `_hydrate` and `_fire` — is
"wherever restic and checkpoint files are first materialized": the
staging dir when remote, the sample checkpoints dir when local.
"""

from __future__ import annotations

import os
import shutil
import stat
from functools import partial
from pathlib import Path, PurePosixPath

import anyio.to_thread

from inspect_ai._util.appdirs import inspect_cache_dir
from inspect_ai._util.asyncfiles import is_s3_filename
from inspect_ai._util.file import local_path
from inspect_ai._util.log_layout import is_single_component, log_file_stem
from inspect_ai._util.nofollow import UnsafePathError, ensure_dir, is_link

from .._async_fs import check_adoptable_dir
from ._paths import sample_dir_segment

RESTIC_CONFIG_SUBPATH = "restic/restic-config.json"
"""Sample-root-relative path of the per-sample restic config (password store).

Shared by the writer (`restic_config_path`), the host egress tier ordering,
and the resume-time config validation error in `hydrate` so they cannot
drift apart.
"""


def is_remote_destination(checkpoints_path: str) -> bool:
    """Whether the resolved sample checkpoints dir requires a staging dir."""
    return is_s3_filename(checkpoints_path)


def sample_staging_dir(log_location: str, sample_id: int | str, epoch: int) -> str:
    """Return the per-sample staging dir path (no FS side effects).

    Same dir-name derivation as ``sample_checkpoints_dir`` (via
    ``sample_dir_segment``), so a hostile sample id cannot relocate the
    staging tree out of the eval's staging dir either. The ``__{epoch}``
    suffix is spelled here rather than through ``sample_dir_name`` because
    ``sample_checkpoints_dir`` imports this module (an import cycle).
    """
    return f"{_eval_staging_dir(log_location)}/{sample_dir_segment(sample_id)}__{epoch}"


def check_eval_staging_dir(log_location: str) -> str:
    """Return the eval staging dir path, refusing one fsspec would misread.

    Checked when a task with a remote checkpoints dir starts, so an unusable
    staging dir fails the task before any checkpoint I/O. Nothing is
    created, the user cache dir included.

    Raises:
        ValueError: The path holds ``::`` (from the cache dir or the log
            name), which fsspec reads as a chained URL, so the native checks
            and the checkpoint metadata would use different paths; or the
            log's name is not one local path component (see
            :func:`_eval_staging_dir`).
    """
    eval_dir = _eval_staging_dir(log_location)
    if "::" in eval_dir:
        raise ValueError(
            f"Checkpoint staging dir {eval_dir} holds '::', which fsspec reads "
            "as a chained URL. Use a user cache dir (XDG_CACHE_HOME on Linux) "
            "and a log name without '::'."
        )
    return eval_dir


def check_sample_staging_dir(
    log_location: str, sample_id: int | str, epoch: int
) -> str:
    """Return the sample staging dir path, refusing one fsspec would misread.

    Nothing is created, the user cache dir included.

    Raises:
        ValueError: :func:`check_eval_staging_dir` refuses the eval staging
            dir.
        CheckpointNameError: The sample id has no checkpoint dir name.
    """
    check_eval_staging_dir(log_location)
    return sample_staging_dir(log_location, sample_id, epoch)


async def ensure_sample_staging_dir(
    log_location: str, sample_id: int | str, epoch: int
) -> str:
    """Create (idempotent) and return the sample staging dir path.

    Always host-local (under ``inspect_cache_dir``). The sample dir is
    private: created ``0700``, and an existing one that is a link, owned
    by another user or open to group or others is refused with
    ``UnsafePathError``, as is a link at the eval staging dir above it or,
    on POSIX, an existing one owned by another user. Further ancestors are
    the user's own cache dir and are not checked.

    Raises:
        ValueError: The staging dir path is refused by
            :func:`check_sample_staging_dir`. Raised before anything is
            created.
    """
    sample_dir = check_sample_staging_dir(log_location, sample_id, epoch)

    def ensure() -> None:
        eval_staging_dir = _eval_staging_dir(log_location)
        check_adoptable_dir(eval_staging_dir)
        ensure_dir(eval_staging_dir)
        ensure_dir(sample_dir, private=True)

    await anyio.to_thread.run_sync(ensure)
    return sample_dir


async def clear_sample_staging_dir(
    log_location: str, sample_id: int | str, epoch: int
) -> None:
    """Delete the sample staging dir if it exists.

    Staging is a cache of the destination, never the committed state:
    it is cleared before a resume repopulates it from the destination
    (so restore and resume detection see the same checkpoint), and when
    a sample that ran here is re-run from scratch. Sample-level
    ``retry_on_error`` resumes also repopulate it from the destination;
    uncommitted staging data must not become the resumed state.

    A link or a non-directory at the staging path raises
    ``UnsafePathError`` rather than being left in place. When the eval
    staging dir above it is a link, not a directory or (on POSIX) owned by
    another user, nothing is cleared:
    the sample's staging dir is not there, and
    :func:`ensure_sample_staging_dir` refuses that dir when the sample uses
    staging. A path :func:`check_sample_staging_dir` refuses raises
    ``ValueError`` before anything is removed.
    """
    sample_dir = check_sample_staging_dir(log_location, sample_id, epoch)
    await anyio.to_thread.run_sync(
        _remove_dir_tree, _eval_staging_dir(log_location), sample_dir
    )


def _remove_dir_tree(parent: str, path: str) -> None:
    # the parent is checked first: looking up `path` follows a link there
    try:
        check_adoptable_dir(parent)
    except UnsafePathError:
        return
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if is_link(st) or not stat.S_ISDIR(st.st_mode):
        raise UnsafePathError(
            f"Refusing to clear {path}: it is a link or not a directory."
        )
    shutil.rmtree(path, ignore_errors=True)


def restic_dir(sample_root: str) -> str:
    """Path to the per-sample restic subdir.

    Contains ``host/`` and ``sandboxes/<name>/`` restic repos plus
    ``restic-config.json`` (the per-sample restic password file).
    """
    return f"{sample_root}/restic"


def host_repo_dir(sample_root: str) -> str:
    """Path to the per-sample host restic repo."""
    return f"{sample_root}/restic/host"


def restic_config_path(sample_root: str) -> str:
    """Path to the per-sample restic config file (password store)."""
    return f"{sample_root}/{RESTIC_CONFIG_SUBPATH}"


def context_dir(sample_root: str) -> str:
    """Path to the per-sample context subdir (restic backup source)."""
    return f"{sample_root}/context"


def _eval_staging_dir(log_location: str) -> str:
    """The eval staging dir: the log's name as written, under the user cache.

    The cache dir is not created here; ``ensure_dir`` creates it.

    Raises:
        ValueError: The log's name is not one local path component, so it
            would not name its own dir under the cache.
    """
    stem = log_file_stem(log_location)
    if not is_single_component(stem):
        raise ValueError(
            f"Log name {stem!r} is not a single local path component, so it "
            "cannot name a checkpoint staging dir."
        )
    return str(inspect_cache_dir("checkpoints", create=False) / stem)


async def ensure_context_dir(sample_root: str, *, private: bool) -> str:
    """Create (idempotent) and return the context subdir path.

    A link at the context dir raises ``UnsafePathError``. With
    ``private`` (the sample root is the sample staging dir) it is also
    created ``0700``, and an existing one owned by another user or open
    to group or others is refused, as for the sample staging dir.
    """
    p = context_dir(sample_root)
    await anyio.to_thread.run_sync(partial(ensure_dir, local_path(p), private=private))
    return p


async def ensure_storage_dir(sample_root: str, storage_subpath: str) -> None:
    """Create a snapshot strategy's storage dir under ``sample_root``.

    Each component of ``storage_subpath`` is created if absent, and a link
    at any of them raises ``UnsafePathError``, so files the strategy copies
    out of the sandbox land under ``sample_root``. Links above
    ``sample_root`` are not checked.
    """

    def ensure() -> None:
        path = Path(local_path(sample_root))
        for part in PurePosixPath(storage_subpath).parts:
            path = path / part
            ensure_dir(path)

    await anyio.to_thread.run_sync(ensure)
