"""Resume payload copying — the transport half of checkpoint resume.

Copying replicates sample checkpoint dirs from the attempt being retried
into the new attempt's eval checkpoints dir, verbatim: every file a
sample dir holds (the host restic repo, each sandbox strategy's storage
area, the restic config, the strategy pin, the checkpoint files) except
the live ``context/`` working dir, whose contents are already inside
the host repo. The copy knows nothing about the layout beneath a sample
dir — strategy storage areas are opaque file trees — which is what
lets ``hydrate`` skip any per-strategy "adopt prior state" step. It is
pure file transport — no sandboxes, no live framework state; that is
hydration's restore side (``hydrate.py``), which runs later, at sample
start, and never writes anything a future retry needs.

The design is one rule with two supports:

- **A retry's log is its checkpoint commit point.** ``copy_resume_payloads``
  runs at retry startup before ``log_start`` — nothing writes the
  destination log before that — so a copy failure raises with no
  destination log written, and the attempt dies without one. Retries
  only ever source the newest log that *exists*, so a log's existence
  proves its checkpoint dirs are complete; a dead attempt's partial
  copies are unreachable orphans. Nothing reads a dir while it is being
  copied, so the copy needs no internal ordering.
- **The copy replicates the whole attempt.** Every sample dir the
  source has is copied — completed samples included. Checkpoints are a
  permanent record (planned work allows branching from arbitrary
  checkpoints), so each attempt with a log is a complete,
  self-contained archive and everything older is superseded, unless
  ``retention="delete"`` removes it (see ``task_run``). The one
  exception: a sample that re-runs from scratch in this attempt (an
  invalidated prior, or a dir with no committed checkpoint) has its
  copied dir discarded before it starts.

Resume detection then never looks past a sample's own dir
(``resolve_resume_checkpoint``): a sample either has a committed
checkpoint in this attempt or it runs fresh.
"""

from __future__ import annotations

import os
import shutil
import stat
from functools import partial
from logging import getLogger
from typing import BinaryIO, Callable, Iterable

import anyio
import anyio.to_thread

from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import (
    AsyncFilesystem,
    get_async_filesystem,
    is_s3_filename,
    s3_bucket_and_key,
)
from inspect_ai._util.file import dirname, filesystem, local_path
from inspect_ai._util.nofollow import Directory, UnsafePathError, ensure_dir, is_link
from inspect_ai._util.trace import trace_action

from ._async_fs import async_mkdir, is_local_path
from ._layout._paths import (
    contained_component,
    contained_relative,
    segment_may_differ_by_backend,
)
from ._layout.sample_checkpoints_dir import checkpoint_file_id
from ._layout.staging_dir import RESTIC_CONFIG_SUBPATH
from ._snapshot.pin import STRATEGY_PIN_SUBPATH

logger = getLogger(__name__)

# How many samples copy concurrently during the startup copy, and how
# many files copy concurrently within one sample dir. Their product is
# one task's share of the process-wide S3 client's 50-connection pool;
# concurrent tasks (eval_set max_tasks) share it, and requests queue on
# the pool when they exceed it.
_STARTUP_COPY_CONCURRENCY = 8
_SAMPLE_FILE_COPY_CONCURRENCY = 6

# Top-level names in a sample dir that are not payload. ``context/`` is
# the host restic backup source — its committed contents live in the
# host repo, and restore re-materializes it from there.
_EXCLUDED_TOP_LEVEL: frozenset[str] = frozenset({"context"})


async def copy_resume_payloads(
    *,
    source_eval_dir: str,
    destination_eval_dir: str,
) -> None:
    """Copy every sample dir from the retried attempt into this one.

    Runs at retry startup, before the destination log's first write —
    a failure here must raise before ``log_start`` so the attempt dies
    without a destination log and the next retry falls back to the
    newest log that exists (whose checkpoint dirs are complete by the
    same rule). Source and destination never coincide: a log location
    repeats only when the prior attempt wrote no log, and retries never
    source such an attempt.

    A ``file://`` side is resolved to its plain path before any name is
    joined onto it: the local copy sink resolves ``file://`` URIs with
    ``local_path``, which percent-decodes, so a validated segment such
    as ``%2e%2e`` joined onto a URI would reach the OS as ``..``. The
    string containment validated must be the string the OS receives.

    A local destination eval dir and each sample dir in it are created if
    absent. An existing one is used only if it is a directory owned by the
    current user, not a link; anything else raises ``UnsafePathError``.
    """
    source_eval_dir = local_path(source_eval_dir)
    destination_eval_dir = local_path(destination_eval_dir)
    assert source_eval_dir != destination_eval_dir

    with trace_action(
        logger,
        "Checkpoint Resume Copy",
        f"eval {source_eval_dir} -> {destination_eval_dir}",
    ):
        await _ensure_owned_dir(destination_eval_dir)
        sample_dirs = await _dir_names(source_eval_dir)
        if is_local_path(source_eval_dir) != is_local_path(destination_eval_dir):
            _check_same_name_on_both_sides(source_eval_dir, sample_dirs)
        if sample_dirs:
            logger.info(
                f"Checkpoint resume: copying {len(sample_dirs)} sample "
                f"dir(s) from {source_eval_dir}"
            )
            limiter = anyio.CapacityLimiter(_STARTUP_COPY_CONCURRENCY)
            await tg_collect(
                [
                    partial(
                        _copy_sample_dir,
                        source_eval_dir,
                        destination_eval_dir,
                        name,
                        limiter,
                    )
                    for name in sample_dirs
                ]
            )


async def _copy_sample_dir(
    source_eval_dir: str,
    destination_eval_dir: str,
    name: str,
    limiter: anyio.CapacityLimiter,
) -> None:
    async with limiter:
        await _ensure_owned_dir(f"{destination_eval_dir}/{name}")
        await copy_payload_files(
            f"{source_eval_dir}/{name}", f"{destination_eval_dir}/{name}"
        )


def _check_same_name_on_both_sides(source_eval_dir: str, names: list[str]) -> None:
    """Refuse a local/remote copy of a sample dir whose name differs between the two.

    On Windows a sample id with a ``:`` has a hashed local dir name and a
    verbatim object-store key, so a copy under the source's name would not
    be found on resume (see ``segment_may_differ_by_backend``).
    """
    for name in names:
        if segment_may_differ_by_backend(name):
            raise ValueError(
                f"resume copy: sample dir {name!r} under {source_eval_dir} cannot "
                "be copied between local and remote storage on Windows, where "
                "its name may differ between the two. Keep the retry's "
                "checkpoints on the same kind of storage as the original's."
            )


async def _ensure_owned_dir(path: str) -> None:
    if is_local_path(path):
        await anyio.to_thread.run_sync(partial(ensure_dir, path, owned=True))
    else:
        await async_mkdir(path)


async def _dir_names(base: str) -> list[str]:
    """Terminal names of ``base``'s immediate subdirectories (missing → []).

    Each name is joined onto the destination eval dir, and the listing is
    untrusted (an object store yields whatever keys the prefix holds), so
    a name that is not one contained path component raises rather than
    walking the copy out of the destination. The startup copy never skips
    silently, so the error names the dir and the remedy (remove it from the
    source), since it recurs on every retry until then.

    The name is the URI's own terminal segment, not ``basename()``: that
    helper strips every trailing slash and flips backslashes, so a doubled
    slash key (``<eval>//``) would collapse to the eval dir's name and a
    local dir named with a backslash to the part after it, both passing
    containment and then copying nothing. ``iter_dirs`` yields exactly one
    trailing slash.

    A local ``base`` is listed without following links: a link at ``base``
    or among its entries raises ``UnsafePathError``.
    """
    if is_local_path(base):
        uris = await anyio.to_thread.run_sync(_local_dir_names, base)
    else:
        uris = await _remote_dir_names(base)
    names: list[str] = []
    for uri in uris:
        name = uri.removesuffix("/").rsplit("/", 1)[-1]
        try:
            contained_component(name)
        except ValueError as exc:
            raise ValueError(
                f"resume copy: sample dir name {name!r} under {base} "
                f"cannot be copied: {exc}. Remove that directory from the "
                "source checkpoints dir to retry."
            ) from exc
        names.append(name)
    return names


async def _remote_dir_names(base: str) -> list[str]:
    try:
        return [uri async for uri in get_async_filesystem().iter_dirs(base)]
    except FileNotFoundError:
        return []


def _local_dir_names(base: str) -> list[str]:
    try:
        Directory(base).close()
    except FileNotFoundError:
        return []
    names: list[str] = []
    with os.scandir(base) as entries:
        for entry in entries:
            st = entry.stat(follow_symlinks=False)
            if is_link(st):
                raise _link_refused(entry.path)
            if stat.S_ISDIR(st.st_mode):
                names.append(entry.name)
    return names


async def copy_payload_files(source_dir: str, destination_dir: str) -> list[str]:
    """Copy one sample dir's checkpoint payload to another sample dir.

    Either side may be local or remote. Copies every file under the
    source except the live ``context/`` dir, bounded-parallel — restic
    repos hold many small pack files, and one awaited round-trip per
    file would serialize the startup path that gates the whole retry.
    Also used by ``hydrate`` to pull a remote destination's payload into
    its local staging dir. A missing or empty source copies nothing.

    Returns the list of paths written, relative to ``destination_dir``.
    ``file://`` URIs are resolved to plain paths first, for the reason
    given on ``copy_resume_payloads``.

    A local source is read without following links: a link or any entry
    that is not a regular file or directory raises ``UnsafePathError``. A
    local destination is created if absent and must not be a link; the
    directories and files under it are created exclusively, without
    following links.
    """
    source_dir = local_path(source_dir)
    destination_dir = local_path(destination_dir)
    rels = await _list_payload(source_dir)
    await _copy_payload_data(source_dir, destination_dir, rels)
    return rels


async def _list_payload(source_dir: str) -> list[str]:
    """Files under ``source_dir``, relative to it, minus the excluded top-level dirs.

    Exclusion runs before containment: an excluded dir's entries are never
    joined onto the destination, so an odd key beneath ``context/`` must not
    fail the retry over a path the copy would not have touched.
    """
    if is_local_path(source_dir):
        rels = await anyio.to_thread.run_sync(_list_local_files, source_dir)
    else:
        async_fs = get_async_filesystem()
        try:
            uris = [
                uri async for uri in async_fs.iter_files(source_dir, recursive=True)
            ]
        except FileNotFoundError:
            uris = []
        rels = _relativize(source_dir, uris)
    rels = [rel for rel in rels if rel.split("/", 1)[0] not in _EXCLUDED_TOP_LEVEL]
    _check_contained(source_dir, rels)
    for rel in rels:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            _check_not_metadata_dir(source_dir, "/".join(parts[:depth]))
    return rels


def _is_metadata_path(rel: str) -> bool:
    """Whether ``rel`` is where a sample dir keeps a checkpoint or metadata file."""
    if "/" not in rel:
        return checkpoint_file_id(rel) is not None
    return rel in (RESTIC_CONFIG_SUBPATH, STRATEGY_PIN_SUBPATH)


def _check_not_metadata_dir(source_dir: str, rel: str) -> None:
    """Refuse a directory at a checkpoint or metadata file name.

    Copied as a container, an empty one would vanish and a resume would
    fall back to an older checkpoint or no metadata; read in place it is
    refused, so the copy refuses it too.
    """
    if _is_metadata_path(rel):
        raise UnsafePathError(
            f"checkpoint resume: refusing to use {source_dir}/{rel}: it is not "
            "a regular file."
        )


def check_local_payload(sample_dir: str) -> None:
    """Refuse a link or special entry in a local sample dir's payload.

    Applies the check the startup copy makes on its source (``context/``
    excluded) to a sample dir used in place: a same-log resume, or a fresh
    sample reusing an earlier attempt's tree, hands the restic repos and
    strategy storage areas to consumers that open their contents by path.
    Raises ``UnsafePathError``.
    """
    _list_local_files(local_path(sample_dir))


def _list_local_files(root: str) -> list[str]:
    """Regular files under ``root``, relative to it, listed without following links.

    The excluded top-level dirs are not walked. A missing ``root`` has no
    files.
    """
    try:
        Directory(root).close()
    except FileNotFoundError:
        return []
    rels: list[str] = []
    pending = [(root, "")]
    while pending:
        path, prefix = pending.pop()
        with os.scandir(path) as entries:
            for entry in entries:
                if not prefix and entry.name in _EXCLUDED_TOP_LEVEL:
                    continue
                st = entry.stat(follow_symlinks=False)
                if is_link(st):
                    raise _link_refused(entry.path)
                if stat.S_ISDIR(st.st_mode):
                    _check_not_metadata_dir(root, f"{prefix}{entry.name}")
                    pending.append((entry.path, f"{prefix}{entry.name}/"))
                elif stat.S_ISREG(st.st_mode):
                    rels.append(f"{prefix}{entry.name}")
                else:
                    raise UnsafePathError(
                        f"checkpoint resume: refusing to use {entry.path}: it is "
                        "not a regular file or directory."
                    )
    return rels


def _link_refused(path: str) -> UnsafePathError:
    return UnsafePathError(
        f"checkpoint resume: refusing to use {path}: it is a link. Inspect does "
        "not create links in a checkpoints dir; remove it to retry."
    )


def _normalize_s3_uri(uri: str) -> str:
    """The form ``iter_files`` yields: bucket and key with no leading slashes."""
    bucket, key = s3_bucket_and_key(uri)
    return f"s3://{bucket}/{key}"


def _relativize(base: str, uris: Iterable[str]) -> list[str]:
    """Paths of ``uris`` relative to ``base``.

    ``iter_files`` yields URIs verbatim-prefixed by ``base`` for S3, but
    fsspec-normalized (absolute) for local sources — so slicing by
    ``len(base)`` mangles local relative sources. For local bases,
    normalize both sides the same way fsspec does before stripping the
    prefix. (S3 is handled without touching fsspec's s3fs, which is
    unavailable under the trio backend.)

    The results are verbatim remainders, not yet checked for containment:
    ``_check_contained`` runs on the subset that is actually copied.
    """
    normalize: Callable[[str], str] = (
        _normalize_s3_uri
        if is_s3_filename(base)
        else filesystem(base).fs._strip_protocol
    )
    prefix = normalize(base).rstrip("/") + "/"
    stripped = [normalize(uri) for uri in uris]
    assert all(path.startswith(prefix) for path in stripped), (stripped, prefix)
    return [path[len(prefix) :] for path in stripped]


def _check_contained(base: str, rels: Iterable[str]) -> None:
    """Raise unless every path in ``rels`` stays inside the dir it is joined onto.

    Every relative path is joined onto the destination sample dir, and
    the listing is untrusted: an object-store key may carry ``..``
    segments, a doubled slash or a leading slash. A path that is not
    contained raises rather than being copied anywhere, so a key is
    copied exactly or not at all.
    """
    for rel in rels:
        try:
            contained_relative(rel)
        except ValueError as exc:
            raise ValueError(
                f"resume copy: entry {rel!r} under {base} cannot be copied: {exc}"
            ) from exc


async def _copy_payload_data(
    source_dir: str, destination_dir: str, rels: list[str]
) -> None:
    """Bounded-parallel copy of ``rels`` from one sample dir to another."""
    async_fs = get_async_filesystem()
    source_local = is_local_path(source_dir)
    destination_local = is_local_path(destination_dir)
    with trace_action(logger, "Checkpoint Resume Copy", "fs-copy payload"):
        if destination_local:
            await anyio.to_thread.run_sync(_create_local_dirs, destination_dir, rels)
        else:
            for parent in {dirname(f"{destination_dir}/{rel}") for rel in rels}:
                await async_mkdir(parent)
        limiter = anyio.CapacityLimiter(_SAMPLE_FILE_COPY_CONCURRENCY)

        async def copy_one(rel: str) -> None:
            async with limiter:
                await _copy_file(
                    async_fs,
                    source_dir,
                    destination_dir,
                    rel,
                    source_local,
                    destination_local,
                )

        await tg_collect([partial(copy_one, rel) for rel in rels])


async def _copy_file(
    async_fs: AsyncFilesystem,
    source_dir: str,
    destination_dir: str,
    rel: str,
    source_local: bool,
    destination_local: bool,
) -> None:
    """Copy ``rel``; a local side is opened without following links.

    A local destination file is created exclusively, so an existing entry
    at its name (a link included) raises ``UnsafePathError``. A
    remote-to-local copy then downloads to a temporary file beside it and
    renames the download into place.
    """
    source = f"{source_dir}/{rel}"
    destination = f"{destination_dir}/{rel}"
    if destination_local:
        if source_local:
            await anyio.to_thread.run_sync(
                _copy_local, source_dir, destination_dir, rel
            )
        else:
            await anyio.to_thread.run_sync(_claim_file, destination_dir, rel)
            await async_fs.get_file(source, destination)
    elif source_local:
        with await anyio.to_thread.run_sync(_open_source, source_dir, rel) as src:
            await async_fs.write_file_streaming(destination, src)
    else:
        await async_fs.copy_file(source, destination)


def _open_source(source_dir: str, rel: str) -> BinaryIO:
    with Directory(source_dir) as directory:
        return directory.open_file(rel)


def _copy_local(source_dir: str, destination_dir: str, rel: str) -> None:
    with (
        _open_source(source_dir, rel) as src,
        _create_file(destination_dir, rel) as dst,
    ):
        shutil.copyfileobj(src, dst)


def _create_local_dirs(root: str, rels: list[str]) -> None:
    """Create the directories ``rels`` need under ``root``.

    ``root`` is created if absent and must not be a link. Every directory
    under it is created exclusively through a handle to its parent, so an
    existing entry (a link included) raises ``UnsafePathError``.
    """
    ensure_dir(root)
    dirs = sorted(
        {
            "/".join(parts[:depth])
            for parts in (rel.split("/") for rel in rels)
            for depth in range(1, len(parts))
        },
        key=lambda d: (d.count("/"), d),
    )
    with Directory(root) as top:
        for rel_dir in dirs:
            parent, _, name = rel_dir.rpartition("/")
            try:
                if parent:
                    with top.subdir(parent) as directory:
                        directory.mkdir(name)
                else:
                    top.mkdir(name)
            except FileExistsError:
                raise _occupied(root, rel_dir) from None


def _claim_file(root: str, rel: str) -> None:
    """Create ``rel`` under ``root`` empty, as :func:`_create_file` does."""
    _create_file(root, rel).close()


def _create_file(root: str, rel: str) -> BinaryIO:
    """Create ``rel`` under ``root`` exclusively, without following links.

    An existing entry at ``rel`` (a link included) raises ``UnsafePathError``.
    """
    with Directory(root) as top:
        parent, _, name = rel.rpartition("/")
        try:
            if not parent:
                return top.create_file(name)
            with top.subdir(parent) as directory:
                return directory.create_file(name)
        except FileExistsError:
            raise _occupied(root, rel) from None


def _occupied(root: str, rel: str) -> UnsafePathError:
    return UnsafePathError(
        f"resume copy: refusing to copy into {root}/{rel}: it already exists."
    )
