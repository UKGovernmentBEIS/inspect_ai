"""Seeding one sample's checkpoint dirs from a checkpoint source.

``seed_from_source`` starts one sample of a new eval from a checkpoint
of a sample in another eval's log (a ``CheckpointSource``). At task
start, before the new log is first written, it copies the source sample
dir into a host-local work dir without the checkpoint files above the
chosen checkpoint, trims the repos there to what the remaining
checkpoints record (``trim_to_committed``), and copies the trimmed dir
to every epoch's sample dir with a source record (``source.json``). The
ordinary resume path then restores it like a retry's copy.

The trim deletes the data of the source's later checkpoints, which no
sample of the new eval may read: the restore sends a sandbox's whole
repo into the sandbox, where root can read the repo password. The trim
rewrites packs (``restic prune``), which is safe here and nowhere else:
the work dir is a private copy that no sandbox has received and no
egress manifest covers. For a remote destination the work dir is the
first epoch's staging dir, so the later data never reaches the
destination; for a local one it is the first epoch's sample dir.
"""

from __future__ import annotations

import shutil
from functools import partial
from logging import getLogger
from typing import Iterable, Sequence

import anyio

from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import get_async_filesystem, is_s3_filename
from inspect_ai._util.file import filesystem, local_path
from inspect_ai._util.log_layout import eval_checkpoints_dir
from inspect_ai._util.trace import trace_action
from inspect_ai.util._restic import resolve_restic

from ._layout.sample_checkpoints_dir import (
    SOURCE_RECORD_FILE,
    checkpoint_file_id,
    ensure_restic_config,
    resolve_source_checkpoint_id,
    sample_checkpoints_dir,
    scan_committed_checkpoints,
    write_source_record,
)
from ._layout.schemas import CheckpointSourceRecord
from ._layout.staging_dir import (
    clear_sample_staging_dir,
    ensure_sample_staging_dir,
    host_repo_dir,
    is_remote_destination,
)
from ._repo_ops import drop_orphan_snapshots, prune_unreferenced_data
from ._resume_copy import _STARTUP_COPY_CONCURRENCY, copy_payload_files
from ._snapshot import (
    SnapshotContext,
    committed_snapshots_for,
    snapshot_strategy_name,
    strategy_storage_subpath,
)
from ._snapshot.registry import create_strategy_named
from .config import CheckpointSource

logger = getLogger(__name__)


async def seed_from_source(
    *,
    source: CheckpointSource,
    destination_eval_dir: str,
    epochs: Sequence[int],
    log_location: str,
) -> int:
    """Seed this eval's dirs for one sample from a checkpoint in another eval.

    Copies the source sample's checkpoints dir, cut at the chosen
    checkpoint and trimmed, into this eval's dir for the same sample id
    and each of ``epochs``. The checkpoint files above the chosen one
    and the source's own source record are left out. The source is read
    once, into the work dir; the other epochs' dirs are copied from the
    first epoch's dir within the destination. Each copy gets a record of
    this source, written after every payload, so a dir holding a record
    holds the whole payload. The source is only read. If the seed fails,
    the destination dirs are removed (best effort) before the error
    propagates; a cancelled seed leaves them. The staging dir is removed
    on every exit.

    Runs before the destination log's first write, for the reason given
    on ``copy_resume_payloads``; the checkpoint is resolved before
    anything is written.

    Returns:
        The resolved checkpoint id.

    Raises:
        ValueError: The named checkpoint is missing or does not parse,
            or, with none named, the source holds no committed checkpoint,
            or the destination is the source's own eval checkpoints dir,
            or the trim refuses the copy (see ``trim_to_committed``).
    """
    source_eval_dir = local_path(eval_checkpoints_dir(source.log, None))
    destination_eval_dir = local_path(destination_eval_dir)
    if destination_eval_dir == source_eval_dir:
        raise ValueError(
            "checkpoint source: the destination is the source's own checkpoints "
            f"dir {source_eval_dir}"
        )
    source_dir = sample_checkpoints_dir(source_eval_dir, source.sample_id, source.epoch)
    checkpoint_id = await resolve_source_checkpoint_id(source_dir, source.checkpoint_id)
    record = CheckpointSourceRecord(
        log=source.log,
        sample_id=source.sample_id,
        epoch=source.epoch,
        checkpoint_id=checkpoint_id,
    )
    destination_dirs = [
        sample_checkpoints_dir(destination_eval_dir, source.sample_id, epoch)
        for epoch in epochs
    ]
    first = destination_dirs[0]
    staged = is_remote_destination(first)
    limiter = anyio.CapacityLimiter(_STARTUP_COPY_CONCURRENCY)

    def up_to_the_checkpoint(rel: str) -> bool:
        return (
            rel != SOURCE_RECORD_FILE
            and (checkpoint_file_id(rel) or 0) <= checkpoint_id
        )

    async def copy_first_to(destination_dir: str) -> None:
        async with limiter:
            await copy_payload_files(first, destination_dir)

    with trace_action(
        logger,
        "Checkpoint Source Seed",
        f"{source_dir} at checkpoint {checkpoint_id} -> {destination_eval_dir}",
    ):
        try:
            if staged:
                # restic cannot run against S3; a crashed run may have left files
                await clear_sample_staging_dir(
                    log_location, source.sample_id, epochs[0]
                )
                work = await ensure_sample_staging_dir(
                    log_location, source.sample_id, epochs[0]
                )
            else:
                work = first
            await copy_payload_files(source_dir, work, include=up_to_the_checkpoint)
            await trim_to_committed(work)
            if staged:
                await copy_payload_files(work, first)
            await tg_collect([partial(copy_first_to, d) for d in destination_dirs[1:]])
            for d in destination_dirs:
                await write_source_record(d, record)
        except Exception:
            await _remove_dirs(destination_dirs)
            raise
        finally:
            if staged:
                with anyio.CancelScope(shield=True):
                    await clear_sample_staging_dir(
                        log_location, source.sample_id, epochs[0]
                    )
    return checkpoint_id


async def trim_to_committed(sample_root: str) -> None:
    """Delete what the committed checkpoints in ``sample_root`` do not need.

    Forgets the host snapshots tagged above the latest committed
    checkpoint and every sandbox snapshot no committed checkpoint
    records, then deletes the data only those snapshots referenced. The
    seed runs it on its work dir, after leaving out the checkpoint files
    above the chosen checkpoint.

    Raises:
        ValueError: ``sample_root`` holds no committed checkpoint or no
            host repo, or the latest committed checkpoint names a snapshot
            strategy this build does not know.
    """
    committed = await scan_committed_checkpoints(sample_root)
    if not committed:
        raise ValueError(f"checkpoint source: no committed checkpoint in {sample_root}")
    host_repo = host_repo_dir(sample_root)
    if not await anyio.Path(host_repo).is_dir():
        raise ValueError(f"checkpoint source: no host restic repo in {sample_root}")
    latest = committed[-1]
    try:
        strategies = {
            name: create_strategy_named(snapshot_strategy_name(details))
            for name, details in latest.sandboxes.items()
        }
    except ValueError as ex:
        raise ValueError(f"checkpoint source: {ex} in {sample_root}") from ex

    password = (await ensure_restic_config(sample_root)).restic_password
    restic = await resolve_restic()
    await drop_orphan_snapshots(restic, host_repo, password, latest.checkpoint_id)
    await prune_unreferenced_data(restic, host_repo, password)
    for name, strategy in strategies.items():
        subpath = strategy_storage_subpath(strategy.name, name)
        await strategy.discard_orphans(
            committed_snapshots_for(committed, name),
            SnapshotContext(
                sandbox_name=name,
                storage_dir=f"{sample_root}/{subpath}",
                storage_subpath=subpath,
                secret=password,
                resuming=True,
                purge_discarded=True,
            ),
        )


async def _remove_dirs(dirs: Iterable[str]) -> None:
    """Best-effort removal of each of ``dirs`` and everything under it."""
    async_fs = get_async_filesystem()
    for d in dirs:
        try:
            if not is_s3_filename(d) and filesystem(d).is_local():
                await anyio.to_thread.run_sync(
                    partial(shutil.rmtree, d, ignore_errors=True)
                )
            else:
                for uri in [u async for u in async_fs.iter_files(d, recursive=True)]:
                    await async_fs.delete_file(uri)
        except Exception as ex:
            logger.warning(f"checkpoint source seed: could not remove {d}: {ex}")
