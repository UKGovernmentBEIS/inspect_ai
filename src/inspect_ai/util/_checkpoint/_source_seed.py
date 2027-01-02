"""Seeding one sample's checkpoint dirs from a checkpoint source.

``seed_from_source`` starts one sample of a new eval from a checkpoint
of a sample in another eval's log (a ``CheckpointSource``). At task
start, before the new log is first written, it copies the source sample
dir into a host-local work dir (the first epoch's staging dir) without
the checkpoint files above the chosen checkpoint, trims the repos there
to what the remaining checkpoints record (``trim_to_committed``), and
copies the trimmed dir to every epoch's sample dir with a source record
(``source.json``). The ordinary resume path then restores it like a
retry's copy.

A destination dir only ever receives trimmed data. The trim deletes the
data of the source's later checkpoints, which no sample of the new eval
may read: the restore sends a sandbox's whole repo into the sandbox,
where root can read the repo password. The trim rewrites packs
(``restic prune``), which is safe here and nowhere else: the work dir is
a private copy that no sandbox has received and no egress manifest
covers.
"""

from __future__ import annotations

import os
from functools import partial
from logging import getLogger
from typing import Sequence
from urllib.parse import urlparse

import anyio

from inspect_ai._util._async import tg_collect
from inspect_ai._util.file import absolute_file_path, local_path
from inspect_ai._util.log_layout import eval_checkpoints_dir
from inspect_ai._util.trace import trace_action
from inspect_ai.util._restic import resolve_restic

from ._layout.sample_checkpoints_dir import (
    SOURCE_RECORD_FILE,
    checkpoint_file_id,
    delete_sample_checkpoints_dir,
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
    and each of ``epochs``. The checkpoint files above the chosen one,
    the source's own source record and what a killed checkpoint left
    (``_left_by_a_killed_checkpoint``) are left out. Each copy gets a
    record of this source. The source is only read. A destination dir
    that already exists is removed first, so each holds exactly the
    trimmed copy. If the seed fails, the destination dirs are removed
    (best effort) before the error propagates; a cancelled seed leaves
    them. The staging dir is removed on every exit.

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
    # absolute first: a bare file name has no dir to put the checkpoints dir in
    source_eval_dir = local_path(
        eval_checkpoints_dir(absolute_file_path(source.log), None)
    )
    destination_eval_dir = local_path(destination_eval_dir)
    if _real_dir(destination_eval_dir) == _real_dir(source_eval_dir):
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
    limiter = anyio.CapacityLimiter(_STARTUP_COPY_CONCURRENCY)

    def up_to_the_checkpoint(rel: str) -> bool:
        return (
            rel != SOURCE_RECORD_FILE
            and (checkpoint_file_id(rel) or 0) <= checkpoint_id
            and not _left_by_a_killed_checkpoint(rel)
        )

    async def copy_first_to(destination_dir: str) -> None:
        async with limiter:
            await copy_payload_files(first, destination_dir)

    remove_epoch_dirs = partial(
        delete_sample_checkpoints_dir,
        destination_eval_dir,
        source.sample_id,
        log_location=log_location,
    )

    with trace_action(
        logger,
        "Checkpoint Source Seed",
        f"{source_dir} at checkpoint {checkpoint_id} -> {destination_eval_dir}",
    ):
        try:
            # a crashed run may have left files in the destination dirs or the
            # work dir (the first epoch's staging dir). This runs before the
            # work dir is filled because it also clears the staging dirs
            for epoch in epochs:
                await remove_epoch_dirs(epoch)
            work = await ensure_sample_staging_dir(
                log_location, source.sample_id, epochs[0]
            )
            await copy_payload_files(source_dir, work, include=up_to_the_checkpoint)
            await trim_to_committed(work, checkpoint_id)
            await copy_payload_files(work, first)
            # from the first epoch's dir, so the source is read once
            await tg_collect([partial(copy_first_to, d) for d in destination_dirs[1:]])
            # after every payload: a dir holding a record holds the whole payload
            for d in destination_dirs:
                await write_source_record(d, record)
        except Exception:
            for epoch in epochs:
                try:
                    await remove_epoch_dirs(epoch)
                except Exception as ex:
                    logger.warning(
                        f"checkpoint source seed: could not remove epoch {epoch}'s "
                        f"dirs: {ex}"
                    )
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await clear_sample_staging_dir(
                    log_location, source.sample_id, epochs[0]
                )
    return checkpoint_id


def _real_dir(path: str) -> str:
    """``path`` with its symlinks resolved when it is local, else unchanged."""
    return path if urlparse(path).scheme else os.path.realpath(path)


def _left_by_a_killed_checkpoint(rel: str) -> bool:
    """Whether only a checkpoint that was killed while it was written leaves ``rel``.

    Such a file can hold data from after the chosen checkpoint, and the
    trim cannot delete it, because restic does not list it: a file in
    sandbox egress's scratch dir beside a sandbox's repo, a ``.partial``
    file of an unfinished copy out of the sandbox or extraction into the
    repo, or restic's own ``-tmp-`` file of an unfinished pack write.
    """
    *dirs, name = rel.split("/")
    return (
        any(d.startswith(".egress-") for d in dirs)
        or name.endswith(".partial")
        or "-tmp-" in name
    )


async def trim_to_committed(sample_root: str, checkpoint_id: int) -> None:
    """Delete what the committed checkpoints in ``sample_root`` do not need.

    Forgets the host snapshots tagged above ``checkpoint_id`` and every
    sandbox snapshot no committed checkpoint records, then deletes the
    data only those snapshots referenced.

    Raises:
        ValueError: ``sample_root`` holds no committed checkpoint or no
            host repo, its latest committed checkpoint file records
            another id than ``checkpoint_id``, or that checkpoint names a
            snapshot strategy this build does not know.
    """
    committed = await scan_committed_checkpoints(sample_root)
    if not committed:
        raise ValueError(f"checkpoint source: no committed checkpoint in {sample_root}")
    host_repo = host_repo_dir(sample_root)
    if not await anyio.Path(host_repo).is_dir():
        raise ValueError(f"checkpoint source: no host restic repo in {sample_root}")
    latest = committed[-1]
    if latest.checkpoint_id != checkpoint_id:
        raise ValueError(
            f"checkpoint source: the latest committed checkpoint file in "
            f"{sample_root} records checkpoint {latest.checkpoint_id}, not "
            f"{checkpoint_id}"
        )
    try:
        strategies = {
            name: create_strategy_named(snapshot_strategy_name(details))
            for name, details in latest.sandboxes.items()
        }
    except ValueError as ex:
        raise ValueError(f"checkpoint source: {ex} in {sample_root}") from ex

    password = (await ensure_restic_config(sample_root)).restic_password
    restic = await resolve_restic()
    await drop_orphan_snapshots(restic, host_repo, password, checkpoint_id)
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
