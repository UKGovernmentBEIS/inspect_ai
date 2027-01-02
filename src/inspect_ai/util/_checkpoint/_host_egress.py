"""Host egress: ship sample staging dir → remote sample checkpoints dir.

Runs when the resolved sample checkpoints dir is remote, at the end of
each fire. Mirrors the in-sandbox egress protocol: manifest of files
already shipped, diff against the live staging dir, ship new files in
a safe order, then atomically update the manifest. On resume the
payload itself is already at the destination (copied there at retry
startup; see ``_resume_copy``) — hydrate pulls it into staging and
seeds the manifest with it (:func:`seed_manifest`), so the first
post-resume fire ships only its delta.

The ``context/`` subdir (restic source — host context files restic
backs up) and the manifest file itself are excluded from shipping.
Everything else under the staging dir lands at the destination with
the same relative path.

Safe upload order — destination is valid at every intermediate state:

1. ``restic/host/config``, ``restic/sandboxes/<name>/config``
   (first cycle for each repo)
2. ``restic/**/keys/*`` (first cycle for each repo)
3. ``restic/**/data/**`` (immutable, content-addressed)
4. ``restic/**/index/**`` (immutable; occasional consolidation)
5. ``restic/**/snapshots/**`` (references indexes / data)
6. ``restic/restic-config.json`` (first cycle; password file)
7. ``ckpt-NNNNN.json`` last (commit point at the destination),
   newest id first — so an interrupt mid-tier leaves the latest
   checkpoint in place, never a stale prefix

Within each other tier, files are shipped in lexicographic order. The
manifest write at the end is the commit point for the local "I've
shipped these"; a crash between ship and manifest-replace leaves the
destination ahead of the manifest, and the next fire's diff re-ships
the in-flight files (idempotent because restic content is
content-addressed and checkpoint files overwrite cleanly).
"""

from __future__ import annotations

import json
import os
import re
import stat
from logging import getLogger
from pathlib import Path

import anyio

from inspect_ai._util.asyncfiles import get_async_filesystem
from inspect_ai._util.nofollow import Directory, UnsafePathError, is_link, is_temp_name
from inspect_ai._util.trace import trace_action
from inspect_ai.util._restic import resolve_restic, restic_env

from ._async_fs import async_mkdir
from ._layout.sample_checkpoints_dir import checkpoint_file_id
from ._layout.schemas import Checkpoint, ResticConfig
from ._layout.staging_dir import RESTIC_CONFIG_SUBPATH, is_remote_destination

logger = getLogger(__name__)

MANIFEST_FILENAME = ".egress-manifest.txt"

# Names that are never shipped from the staging dir to the destination.
# ``context/`` is restic's local backup source — its contents are
# captured inside the restic repos and not part of the checkpoint
# state at the destination. The manifest itself is host-local
# bookkeeping, and so are its temp files (``is_temp_name``; the
# ``.tmp`` name is an earlier version's).
_EXCLUDED_TOP_LEVEL: frozenset[str] = frozenset(
    {"context", MANIFEST_FILENAME, f"{MANIFEST_FILENAME}.tmp"}
)


async def host_egress(*, staging_dir: str, destination_dir: str) -> None:
    """Ship newly-written staging files to ``destination_dir``.

    No-op when there are no new files. Uses ``AsyncFilesystem`` for
    all destination I/O, so remote schemes (`s3://`, etc.) honor the
    standard credential resolution.

    Staging entries are classified and opened without following links;
    a link or other non-regular entry raises ``UnsafePathError``.
    """
    with Directory(staging_dir) as staging:
        await _host_egress(staging, destination_dir)


async def _host_egress(staging: Directory, destination_dir: str) -> None:
    shipped = _read_manifest(staging)
    new_files = [
        rel
        for rel in _scan_new_files(staging.path, shipped)
        if _committed_checkpoint_or_other(staging, rel)
    ]
    if not new_files:
        return
    ordered = _safe_order(new_files)
    # Wrap the per-file upload loop so a stalled remote write (the prime
    # stall site for remote destinations) shows up in `inspect trace
    # anomalies` and the in-progress egress is observable live.
    with trace_action(
        logger, "Checkpoint Egress", f"host {staging.path} -> {destination_dir}"
    ):
        async_fs = get_async_filesystem()
        for rel in ordered:
            dst = f"{destination_dir}/{rel}"
            await async_mkdir(_parent_of(dst))
            with staging.open_file(rel) as f:
                await async_fs.write_file_streaming(dst, f)
    uploaded = set(ordered)
    # prune before the manifest write, so an egress that raises (or is
    # cancelled) has not recorded its files as shipped
    if is_remote_destination(destination_dir):
        await _prune_uploaded_packs(staging, uploaded)
    _write_manifest(staging, shipped | uploaded)


async def _prune_uploaded_packs(staging: Directory, uploaded: set[str]) -> None:
    """Keep tree packs for later backups and diffs. Resume downloads a full repo."""
    indexes: dict[str, list[str]] = {}
    for rel in uploaded:
        match = re.fullmatch(
            r"(restic/(?:host|sandboxes/[^/]+))/index/([0-9a-f]{64})", rel
        )
        if match:
            indexes.setdefault(match[1], []).append(match[2])

    for repo, ids in indexes.items():
        try:
            candidates = await _data_packs(staging, repo, ids)
        except Exception:
            logger.debug(
                "Keeping staged packs for %s: cannot classify indexes",
                repo,
                exc_info=True,
            )
            continue

        for rel in candidates & uploaded:
            path = staging.path / rel
            try:
                with Directory(path.parent) as directory:
                    directory.unlink(path.name)
            except OSError:
                logger.debug("Could not remove staged pack %s", rel, exc_info=True)


async def _data_packs(staging: Directory, repo: str, indexes: list[str]) -> set[str]:
    """Classify the whole batch before deleting anything in this repo."""
    with staging.open_file(RESTIC_CONFIG_SUBPATH) as f:
        password = ResticConfig.model_validate_json(f.read()).restic_password
    restic = await resolve_restic()
    repo_path = str(staging.path / repo)
    candidates: set[str] = set()
    seen: set[str] = set()
    for index_id in indexes:
        result = await anyio.run_process(
            [str(restic), "-r", repo_path, "cat", "index", index_id],
            env=restic_env(password),
        )
        packs = json.loads(result.stdout)["packs"]
        if not isinstance(packs, list):
            raise ValueError("Invalid restic index")
        for pack in packs:
            name = pack["id"]
            blobs = pack["blobs"]
            if not re.fullmatch("[0-9a-f]{64}", name) or name in seen:
                raise ValueError("Invalid or duplicate pack id")
            seen.add(name)
            if blobs and all(blob["type"] == "data" for blob in blobs):
                candidates.add(f"{repo}/data/{name[:2]}/{name}")
    return candidates


def seed_manifest(staging_dir: str, files: list[str]) -> None:
    """Record ``files`` (staging-relative) as already at the destination.

    Called by hydrate after pulling the resume payload from the
    destination into staging — those files must not be re-shipped by
    the next fire's egress. A torn checkpoint file is not recorded: the
    next fire re-uses its id, and a manifest entry would make the egress
    skip the valid file written under the same name.
    """
    with Directory(staging_dir) as staging:
        _write_manifest(
            staging,
            _read_manifest(staging)
            | {rel for rel in files if _committed_checkpoint_or_other(staging, rel)},
        )


def _read_manifest(staging: Directory) -> set[str]:
    try:
        with staging.open_file(MANIFEST_FILENAME) as f:
            content = f.read().decode()
    except FileNotFoundError:
        return set()
    return {line for line in content.splitlines() if line}


def _write_manifest(staging: Directory, files: set[str]) -> None:
    staging.write_file(MANIFEST_FILENAME, ("\n".join(sorted(files)) + "\n").encode())


def _scan_new_files(staging: Path, shipped: set[str]) -> list[str]:
    """Staging-relative paths of regular files not yet shipped.

    Entries are classified without following links; a link or any other
    non-regular, non-directory entry raises ``UnsafePathError``.
    """
    new: list[str] = []
    pending: list[tuple[str, str]] = [(str(staging), "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as scan:
            entries = list(scan)
        for entry in entries:
            if not prefix and (
                entry.name in _EXCLUDED_TOP_LEVEL or is_temp_name(entry.name)
            ):
                continue
            rel = f"{prefix}{entry.name}"
            st = entry.stat(follow_symlinks=False)
            if is_link(st):
                raise UnsafePathError(f"Refusing to ship {entry.path}: it is a link.")
            if stat.S_ISDIR(st.st_mode):
                pending.append((entry.path, f"{rel}/"))
            elif not stat.S_ISREG(st.st_mode):
                raise UnsafePathError(
                    f"Refusing to ship {entry.path}: it is not a regular file."
                )
            elif rel not in shipped:
                new.append(rel)
    return new


def _committed_checkpoint_or_other(staging: Directory, rel: str) -> bool:
    if checkpoint_file_id(Path(rel).name) is None:
        return True
    try:
        with staging.open_file(rel) as f:
            Checkpoint.model_validate_json(f.read())
    except UnsafePathError:
        raise
    except Exception:
        return False
    return True


def _safe_order(files: list[str]) -> list[str]:
    """Sort new files into the safe upload tiers (see module docstring)."""
    config_keys: list[str] = []
    data: list[str] = []
    index: list[str] = []
    snapshots: list[str] = []
    restic_config: list[str] = []
    checkpoint_files: list[str] = []
    other: list[str] = []
    for f in files:
        parts = f.split("/")
        if f == RESTIC_CONFIG_SUBPATH:
            restic_config.append(f)
        elif checkpoint_file_id(parts[-1]) is not None:
            checkpoint_files.append(f)
        elif "data" in parts:
            data.append(f)
        elif "index" in parts:
            index.append(f)
        elif "snapshots" in parts:
            snapshots.append(f)
        elif parts[-1] == "config" or "keys" in parts:
            config_keys.append(f)
        else:
            other.append(f)
    return (
        sorted(config_keys)
        + sorted(data)
        + sorted(index)
        + sorted(snapshots)
        + sorted(other)
        + sorted(restic_config)
        # newest checkpoint file first: a per-fire egress ships one, but
        # a multi-file ship interrupted part way through must leave the
        # *latest* at the destination — a stale-prefix dir would resolve
        # to an old checkpoint
        + sorted(
            checkpoint_files,
            key=lambda f: checkpoint_file_id(f.rsplit("/", 1)[-1]) or 0,
            reverse=True,
        )
    )


def _parent_of(path: str) -> str:
    """Return the parent directory of ``path`` for arbitrary URIs."""
    idx = path.rfind("/")
    return path[:idx] if idx > 0 else path
