"""Per-sample checkpoint hydration.

``_hydrate`` is called from ``_CheckpointerSetup.__aenter__`` to set up the
on-disk + in-sandbox state for the sample's checkpointer and return
everything :class:`_EnteredCheckpointer` needs at construction.

For fresh samples (no :class:`ResumeCheckpoint`) ``_hydrate`` mints a
password, inits an empty host restic repo, and has each sandbox's
snapshot strategy provision its sandbox. For resumed samples, the
payload copy into this attempt's sample checkpoints dir has already
happened — at retry startup, before any sample ran (see
``_resume_copy``) — so hydration is the *restore* half: restic-restore
the latest host snapshot into the new context subdir, have each
sandbox strategy restore its latest committed snapshot into the fresh
sandbox, load ``agent_state.json``, and push restored
events/attachments/store into the live framework state. Restore never
writes anything a future retry needs — by the time a sample starts,
its dir already holds the payload (the startup copy replicated every
sample dir from the retried attempt), and resume detection never
resolves anything but the sample's own dir.

Sample-root selection:

- Local destination → sample root = sample checkpoints dir; no
  staging dir.
- Remote destination → sample root = sample staging dir (host-local),
  seeded at hydrate time from the destination's payload, with the host
  egress manifest primed to match so each fire ships only its delta to
  the remote sample checkpoints dir.

Structure:

- ``_hydrate`` (orchestrator): Phase 1 prologue (paths / dirs /
  ``restic/restic-config.json`` / restic binary), then Phase 2 with ``_hydrate_host``
  and ``_hydrate_sandboxes`` in parallel.
- ``_hydrate_host``: host repo init or restore.
- ``_hydrate_sandboxes``: dispatches ``_hydrate_sandbox`` per sandbox in
  parallel.
- ``_hydrate_sandbox``: one sandbox's repo init or restore.

This module owns *only* the I/O-and-state side of hydration. The
agent-facing :class:`_EnteredCheckpointer` is constructed by the caller
using the returned :class:`HydrationResult`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from pydantic import JsonValue
from shortuuid import uuid as shortuuid

from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import get_async_filesystem
from inspect_ai._util.file import local_path
from inspect_ai._util.trace import trace_action, trace_message
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.event._event import Event
from inspect_ai.event._pool import materialize_pooled_events
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.log._transcript import transcript
from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.solver._task_state import sample_state
from inspect_ai.util._restic import init_repo, resolve_restic, restore_repo
from inspect_ai.util._sandbox.context import (
    sandbox,
    sandbox_environments_context_var,
)
from inspect_ai.util._span import current_span_id

from ._host_egress import seed_manifest
from ._layout import host_context
from ._layout._paths import sample_dir_segment
from ._layout.eval_checkpoints_dir import eval_checkpoints_dir
from ._layout.sample_checkpoints_dir import (
    checkpoint_file_id,
    ensure_restic_config,
    ensure_sample_checkpoints_dir,
    scan_committed_checkpoints,
)
from ._layout.schemas import Checkpoint, ResticConfig
from ._layout.staging_dir import (
    RESTIC_CONFIG_SUBPATH,
    clear_sample_staging_dir,
    ensure_context_dir,
    ensure_sample_staging_dir,
    ensure_storage_dir,
    host_repo_dir,
    is_remote_destination,
)
from ._repo_ops import drop_orphan_snapshots
from ._restore_scope import (
    RestoreRoots,
    enforce_home_owner,
    home_owner_uid,
    remove_existing_symlinks,
)
from ._resume_copy import copy_payload_files
from ._snapshot import (
    SandboxSnapshotSession,
    SnapshotContext,
    committed_snapshots_for,
    create_strategy,
    strategy_config_name,
    strategy_storage_subpath,
)
from ._snapshot.pin import (
    check_strategy_pin,
    read_strategy_pin,
    write_strategy_pin,
)
from ._snapshot.registry import KNOWN_STRATEGY_NAMES, STRATEGY_RESTIC
from .checkpointer import ResumeCheckpoint
from .config import ResolvedCheckpointConfig
from .sandbox_paths import resolve_sandbox_backup_paths

if TYPE_CHECKING:
    from inspect_ai.log._tamper_evident import SampleRecordWriter

logger = getLogger(__name__)


def store_record_writer() -> SampleRecordWriter | None:
    """The sample's tamper-evident store writer (None without a store).

    Imported here, not at module load: the store's package imports the
    sample buffer, whose import chain loads this module.
    """
    from inspect_ai.log._tamper_evident._writer import sample_record_writer

    return sample_record_writer()


# Bounds for the restored host context tree (see `restore_repo`). The entry
# bound covers every node restic lists: the context dir's ancestor
# directories (a dozen or so for a deep staging path) plus the flat JSON
# files `host_context` describes, the transcript-store sqlite file with its
# journal side files (in lineages started by earlier versions, which kept it
# in `context/`), and at most a few `.tmp` leftovers from an interrupted
# atomic write — a few dozen nodes. It is set well above that because
# earlier versions restored into a non-empty `context/` on in-run requeue
# and left restic's mirrored source-path chain nested inside it, so each
# requeue's snapshots grew by roughly twenty nodes; those lineages must
# still resume. The byte bound is a generous ceiling on one sample's
# transcript.
_HOST_CONTEXT_MAX_FILES = 4096
_HOST_CONTEXT_MAX_BYTES = 8 * 1024**3


@dataclass
class _HostHydrationResult:
    """Returned by ``_hydrate_host``; consumed by ``_hydrate`` orchestrator.

    Fields are populated from the restored ``<working_dir>/*.json`` files
    on resume; left at their fresh-run defaults otherwise.
    """

    agent_state: dict[str, JsonValue] | None = None
    """From ``agent_state.json`` — values returned by ``track()`` on resume."""

    condensed_events: list[Event] = field(default_factory=list)
    """From ``events.json`` — seeds ``_EnteredCheckpointer._condensed_events``
    so the next fire writes a cumulative snapshot."""

    msg_pool: list[ChatMessage] = field(default_factory=list)
    """From ``events_data.json[messages]`` — seeds the dedup pool."""

    call_pool: list[JsonValue] = field(default_factory=list)
    """From ``events_data.json[calls]`` — seeds the dedup pool."""

    attachments: dict[str, str] = field(default_factory=dict)
    """From ``attachments.json`` — resolves ``attachment://`` refs."""

    store: dict[str, JsonValue] = field(default_factory=dict)
    """From ``store.json`` — restored into the sample Store."""

    assistant_internal: JsonValue | None = None
    """From ``assistant_internal.json`` — restored into the per-provider
    assistant-internal context vars. Restored by ``_CheckpointerSetup.
    __aenter__`` rather than ``_push_host_state``: the push runs in a
    child task, and the restore must run where the solver's context is
    current."""

    sample_runtime: JsonValue | None = None
    """From ``sample_runtime.json`` — restored into sample-root limit
    usage and related in-memory runtime. Restored by ``_CheckpointerSetup.
    __aenter__`` rather than ``_push_host_state``: the push runs in a
    child task, and the restore must run where the solver's context is
    current."""


@dataclass
class HydrationResult:
    """Everything ``_EnteredCheckpointer`` needs at construction."""

    sample_checkpoints_dir: str
    """Destination — local or remote (e.g. ``s3://...``)."""

    sample_staging_dir: str | None
    """Host-local staging dir; ``None`` when destination is local."""

    sample_root: str
    """Where restic and checkpoint files are first materialized. Equals
    ``sample_checkpoints_dir`` when local, ``sample_staging_dir`` when
    remote."""

    context_dir: str
    """Per-sample context subdir — restic's backup source."""

    host_restic: Path
    host_repo: str
    """Path to the host restic repo: ``<sample_root>/restic/host/``."""

    restic_password: str
    host: _HostHydrationResult

    sandbox_sessions: dict[str, SandboxSnapshotSession] = field(default_factory=dict)
    """Effective sandbox name → live snapshot session (strategy instance,
    per-attempt context, and backup paths). The name set comes from
    ``resolve_sandbox_backup_paths``: each live sandbox's default-user
    home dir (XDG cache excluded), with config entries replacing the
    default (empty-path entries opt out)."""


_sample_dir_rename_warned = False
"""Whether the sample-id rename warning has been emitted in this process.

A plain flag, not a lock: hydration runs on the eval's single event loop
thread, so two samples cannot race here.
"""


def _warn_if_sample_dir_renamed(sample_id: int | str) -> None:
    """Warn once per process when a sample id is not its checkpoint dir name.

    ``sample_dir_segment`` rewrites an id that is not used verbatim as a
    directory name (one with a slash, backslash, NUL or the reserved ``~``,
    ``.``/``..``, or over 200 bytes) to a hashed segment. Ids with a ``/``
    used to nest a level down and resume from there, so after an upgrade
    their earlier checkpoints are not found. The warning makes
    that visible at fresh provision, the moment a new name is first used;
    it names the first such id and fires once, because an id shape like
    ``owner/task`` usually runs through a whole dataset and one warning per
    sample would drown the log. Every renamed id is recorded in the trace
    log so the mapping stays recoverable.
    """
    global _sample_dir_rename_warned
    segment = sample_dir_segment(sample_id)
    if segment == str(sample_id):
        return
    trace_message(
        logger,
        "Checkpoint",
        f"sample id {str(sample_id)!r} checkpoints stored under {segment!r}",
    )
    if _sample_dir_rename_warned:
        return
    _sample_dir_rename_warned = True
    logger.warning(
        f"checkpoint: sample id {str(sample_id)!r} is not used as its checkpoint "
        f"directory name; its checkpoints are stored under {segment!r} (further "
        "ids like it are "
        "recorded in the trace log). Checkpoints written by earlier versions "
        "under the raw id are not resumed."
    )


async def hydrate(
    *,
    config: ResolvedCheckpointConfig,
    log_location: str,
    sample_id: int | str,
    epoch: int,
    resume_checkpoint: ResumeCheckpoint | None,
) -> HydrationResult:
    # "hydrate" restores prior state; a fresh sample has nothing to
    # restore — it's first-time provisioning (inject restic + init empty
    # repos). Pick the verb (and trace-action category) accordingly so
    # the log doesn't read "hydrate ... fresh". See working.md §8d notes.
    verb = "hydrate" if resume_checkpoint else "provision"
    action = "Checkpoint Hydrate" if resume_checkpoint else "Checkpoint Provision"

    # Orchestrator-level start marker (the per-step stall-prone I/O is
    # covered by the per-step trace actions below, grouped under `action`).
    trace_message(
        logger,
        "Checkpoint",
        f"{verb} start: sample={sample_id} epoch={epoch} "
        + (f"resume ({resume_checkpoint.attempt})" if resume_checkpoint else "fresh"),
    )

    # Recorded before anything is restored: a resume the tamper-evident
    # store checks stops here, and a crash later still leaves the record.
    store_writer = store_record_writer()
    if resume_checkpoint and store_writer is not None:
        await store_writer.resume(
            resume_checkpoint.checkpoint.checkpoint.checkpoint_id,
            resume_checkpoint.checkpoint.digest,
        )

    # Phase 1: synchronous prologue. After this completes, every Phase 2
    # function can read the password from <sample_root>/restic/restic-config.json
    # and reach restic on the host.
    new_eval_checkpoints_dir = eval_checkpoints_dir(
        log_location, config.checkpoints_location
    )
    if not resume_checkpoint:
        _warn_if_sample_dir_renamed(sample_id)
    new_sample_checkpoints_dir = await ensure_sample_checkpoints_dir(
        new_eval_checkpoints_dir, sample_id, epoch
    )

    # Sample root: where restic + checkpoint files are first materialized.
    # Remote destination → host-local staging; local → destination directly.
    # Staging is a cache of the destination, so on resume it is cleared
    # first and repopulated from the destination below, letting restore
    # and resume detection read the same committed checkpoint.
    if is_remote_destination(new_sample_checkpoints_dir):
        if resume_checkpoint:
            await clear_sample_staging_dir(new_eval_checkpoints_dir, sample_id, epoch)
        sample_staging = await ensure_sample_staging_dir(
            new_eval_checkpoints_dir, sample_id, epoch
        )
        sample_root = sample_staging
    else:
        sample_staging = None
        sample_root = new_sample_checkpoints_dir
    sample_context_dir = await ensure_context_dir(
        sample_root, private=sample_staging is not None
    )

    # remote destination: pull the payload into local staging (restic
    # can't run against S3). The egress manifest is seeded after Phase 2
    # below, once orphan discards have settled what the staging dir holds.
    downloaded: list[str] = []
    if resume_checkpoint and sample_staging is not None:
        downloaded = await copy_payload_files(
            new_sample_checkpoints_dir, sample_staging
        )
    # after the payload copy so a resume reads the source's inherited
    # password rather than minting a fresh one
    if resume_checkpoint:
        restic_config = await _inherit_restic_config(
            sample_root, new_sample_checkpoints_dir
        )
    else:
        restic_config = await ensure_restic_config(sample_root)
    host_restic = await resolve_restic()
    host_repo = host_repo_dir(sample_root)

    # On resume, find the committed checkpoints (checkpoint files are the
    # source of truth — see ``Checkpoint`` design notes). A host snapshot
    # tagged ``ckpt-NNNNN`` with N > the latest id is an orphan from an
    # interrupted fire that completed its capture but never wrote its
    # checkpoint file; a sandbox snapshot is an orphan unless some
    # committed checkpoint records it. ``_hydrate_host`` /
    # ``_hydrate_sandbox`` drop those below so restore materializes the
    # committed snapshot.
    # The restore uses only the checkpoint resume detection read
    # (`ResumeCheckpoint.checkpoint`). The scan of the others serves
    # orphan discards, which keep what they record; a later file that
    # appeared since detection is not committed for this resume.
    committed_checkpoints: list[Checkpoint] = []
    latest_checkpoint: Checkpoint | None = None
    latest_committed_id: int | None = None
    if resume_checkpoint:
        latest_checkpoint = resume_checkpoint.checkpoint.checkpoint
        latest_committed_id = latest_checkpoint.checkpoint_id
        committed_checkpoints = [
            checkpoint
            for checkpoint in await scan_committed_checkpoints(sample_root)
            if checkpoint.checkpoint_id < latest_committed_id
        ] + [latest_checkpoint]

    # Phase 2: host + sandboxes in parallel. Host work runs alongside
    # the per-sandbox fan-out; each sandbox's work is independent of
    # the others. Using a task group directly (rather than `tg_collect`)
    # because the two branches have different return types — only the
    # host branch produces a result that flows to `_EnteredCheckpointer`.
    host_result: _HostHydrationResult | None = None

    # Effective sandbox backup map: explicit config entries plus the
    # default-user home dir auto-included for every other live sandbox.
    # Computed once here so backup (every fire) and hydration agree on
    # the same name set. (The resume payload copy is *not* driven by
    # this set — it copies whatever storage areas the source actually
    # has; see `copy_payload_files`.)
    resolved_backup_paths = await resolve_sandbox_backup_paths(
        config.sandbox_paths or {}
    )
    sandbox_backup_paths = resolved_backup_paths.paths

    # Strategy pin (§4.7 of the design): the strategy that starts a
    # sample's checkpoint lineage is the strategy for its lifetime. On
    # resume, validate the configured strategies against the pin
    # *before* instantiating anything; on fresh samples, write the pin
    # so every dir a retry can resume from carries it.
    configured_strategies = {
        name: strategy_config_name(config.sandbox_strategy_config(name))
        for name in sandbox_backup_paths
    }
    if resume_checkpoint:
        pinned = await read_strategy_pin(sample_root)
        check_strategy_pin(
            pinned=pinned,
            configured=configured_strategies,
            known_strategies=KNOWN_STRATEGY_NAMES,
            default_strategy=STRATEGY_RESTIC,
            live_sandboxes=set(sandbox_environments_context_var.get({}).keys()),
            opted_out={
                name
                for name, paths in (config.sandbox_paths or {}).items()
                if not paths
            },
            unscopable=resolved_backup_paths.unscopable,
        )
        if pinned is None:
            # Pre-pin dir (validated all-default above): write the pin so
            # later retries resume with an explicit record.
            await write_strategy_pin(sample_root, configured_strategies)
    else:
        await write_strategy_pin(sample_root, configured_strategies)

    # One strategy instance + frozen context per sandbox for this attempt.
    sandbox_sessions: dict[str, SandboxSnapshotSession] = {}
    for name, paths in sandbox_backup_paths.items():
        strategy_config = config.sandbox_strategy_config(name)
        storage_subpath = strategy_storage_subpath(
            strategy_config_name(strategy_config), name
        )
        await ensure_storage_dir(sample_root, storage_subpath)
        sandbox_sessions[name] = SandboxSnapshotSession(
            strategy=create_strategy(strategy_config),
            context=SnapshotContext(
                sandbox_name=name,
                storage_dir=f"{sample_root}/{storage_subpath}",
                storage_subpath=storage_subpath,
                secret=restic_config.restic_password,
                resuming=resume_checkpoint is not None,
                max_snapshot_bytes=config.max_sandbox_snapshot_bytes,
            ),
            paths=paths,
        )

    async def _run_host() -> None:
        nonlocal host_result
        host_result = await _hydrate_host(
            resume=resume_checkpoint,
            host_restic=host_restic,
            host_repo=host_repo,
            restic_password=restic_config.restic_password,
            sample_root=sample_root,
            context_dir=sample_context_dir,
            action=action,
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_host)
        tg.start_soon(
            _hydrate_sandboxes,
            resume_checkpoint,
            sandbox_sessions,
            committed_checkpoints,
            action,
        )
    assert host_result is not None  # task group ran _run_host to completion

    if resume_checkpoint and sample_staging is not None:
        # Phase 2's orphan discards ran against the staging copy; mirror
        # them at the destination (which holds the same files, copied
        # verbatim) before seeding the manifest. A discarded path can be
        # re-fired under the same checkpoint id (archive names are
        # deterministic), so neither a stale destination object nor a
        # manifest entry for it may survive.
        staging_root = Path(sample_staging)
        kept = [rel for rel in downloaded if (staging_root / rel).exists()]
        async_fs = get_async_filesystem()
        for rel in set(downloaded) - set(kept):
            await async_fs.delete_file(f"{new_sample_checkpoints_dir}/{rel}")
        seed_manifest(sample_staging, kept)

    trace_message(
        logger, "Checkpoint", f"{verb} complete: sample={sample_id} epoch={epoch}"
    )

    return HydrationResult(
        sample_checkpoints_dir=new_sample_checkpoints_dir,
        sample_staging_dir=sample_staging,
        sample_root=sample_root,
        context_dir=sample_context_dir,
        host_restic=host_restic,
        host_repo=host_repo,
        restic_password=restic_config.restic_password,
        host=host_result,
        sandbox_sessions=sandbox_sessions,
    )


async def _hydrate_host(
    *,
    resume: ResumeCheckpoint | None,
    host_restic: Path,
    host_repo: str,
    restic_password: str,
    sample_root: str,
    context_dir: str,
    action: str,
) -> _HostHydrationResult:
    if resume is None:
        with trace_action(logger, action, "host init"):
            await init_repo(host_restic, host_repo, restic_password)
        return _HostHydrationResult()

    # Resume: the repo is already in the sample root (the startup copy
    # put it there; for remote destinations the staging pull above).
    checkpoint = resume.checkpoint.checkpoint
    await drop_orphan_snapshots(
        host_restic, host_repo, restic_password, checkpoint.checkpoint_id
    )
    with trace_action(logger, action, "host restore"):
        await restore_repo(
            host_restic,
            host_repo,
            restic_password,
            context_dir,
            snapshot_id=checkpoint.host.snapshot_id,
            max_files=_HOST_CONTEXT_MAX_FILES,
            max_bytes=_HOST_CONTEXT_MAX_BYTES,
        )
    # Capture the live span id here (loop thread); the `_current_span_id`
    # ContextVar isn't propagated into the worker thread below.
    parent_span_id = current_span_id()
    result = await anyio.to_thread.run_sync(
        partial(
            _load_host_state,
            context_dir,
            checkpoint,
            parent_span_id,
        )
    )
    result = _push_host_state(result, sample_root, checkpoint.checkpoint_id)
    return result


async def _hydrate_sandboxes(
    resume: ResumeCheckpoint | None,
    sandbox_sessions: dict[str, SandboxSnapshotSession],
    committed_checkpoints: list[Checkpoint],
    action: str,
) -> None:
    if not sandbox_sessions:
        return
    await tg_collect(
        [
            partial(
                _hydrate_sandbox,
                name=name,
                session=session,
                resume=resume,
                committed_checkpoints=committed_checkpoints,
                action=action,
            )
            for name, session in sandbox_sessions.items()
        ]
    )


async def _hydrate_sandbox(
    *,
    name: str,
    session: SandboxSnapshotSession,
    resume: ResumeCheckpoint | None,
    committed_checkpoints: list[Checkpoint],
    action: str,
) -> None:
    """Provision (and on resume, restore) one sandbox via its strategy.

    Call order per the Protocol contract: ``setup`` on both paths, then
    on resume ``discard_orphans`` (keep exactly the snapshots some
    committed checkpoint records for this sandbox) → ``restore``
    (materialize the snapshot the resumed checkpoint records into the
    fresh sandbox, scoped to this attempt's capture paths). A sandbox the
    resumed checkpoint does not record is an error, before anything
    touches the sandbox: the restore takes nothing from another
    checkpoint, so the checkpoint's digest covers all of it. The retry
    startup copy already replicated the storage area into this attempt
    (see ``_resume_copy``).

    On resume, two things happen against the untouched image before
    ``setup`` places anything in the sandbox (see ``_restore_scope``):
    for an auto-included home dir its owner is read, and every restored
    node is re-owned to it after the restore (the strategies restore
    recorded uid/gid as root); and every symlink the image ships under a
    capture root is deleted, so neither the strategy's own state (which
    lives under the root when the default user is root) nor a snapshot
    node is written through one. A hydration that fails after this point
    fails the sample, so the pass leaves nothing a later attempt sees.
    """
    env = sandbox(name)
    strategy, ctx, paths = session
    label = f"resume: sandbox {name!r}"
    home = paths.home
    owner: int | None = None
    if resume is not None:
        checkpoint = resume.checkpoint.checkpoint
        if name not in checkpoint.sandboxes:
            raise RuntimeError(
                f"resume: checkpoint {checkpoint.checkpoint_id} records no snapshot "
                f"for sandbox {name!r}; refusing to restore it from another checkpoint"
            )
        if home is not None:
            owner = await home_owner_uid(env, home, label=label)
        roots = RestoreRoots.from_include(paths.include, label=label)
        await remove_existing_symlinks(env, roots, label=label)
    with trace_action(logger, action, f"sandbox {name} setup"):
        await strategy.setup(env, ctx)
    if resume is None:
        return

    # ends with the resumed checkpoint's snapshot (`hydrate` builds the
    # list so), which discards keep and restore uses
    committed = committed_snapshots_for(committed_checkpoints, name)
    await strategy.discard_orphans(committed, ctx)
    with trace_action(logger, action, f"sandbox {name} restore"):
        await strategy.restore(env, paths, committed[-1].details, ctx)
    if home is not None and owner is not None:
        await enforce_home_owner(env, home, owner, label=label)


async def _inherit_restic_config(sample_root: str, resume_source: str) -> ResticConfig:
    """``ensure_restic_config`` on resume, naming the resume source if the copy is corrupt.

    On resume the config in ``sample_root`` came from ``resume_source``
    (the retry startup copy put it at the destination; for a remote
    destination ``copy_payload_files`` then pulled it into staging). The
    adopted repos open only with the password it carries, so a copy that
    does not parse has no sensible continuation. Bare, the validation
    error would not say which dir holds the bad file.
    """
    try:
        return await ensure_restic_config(sample_root)
    except ValueError as ex:  # pydantic's ValidationError is a ValueError
        raise RuntimeError(
            f"resume: {resume_source}/{RESTIC_CONFIG_SUBPATH} is not a valid "
            f"restic config: {ex}"
        ) from ex


def _load_host_state(
    context_dir: str,
    checkpoint: Checkpoint,
    parent_span_id: str | None,
) -> _HostHydrationResult:
    """Read restored host context and prepare resume state.

    This runs in a worker thread, so it only reads files and builds Python
    objects. It materializes pooled event refs, synthesizes the trailing
    ``CheckpointEvent`` from the latest checkpoint file, wraps prior-run spans,
    and returns the host state that the loop thread will push into Transcript,
    Store, and the checkpointer transcript store.
    """
    ctx = host_context.read(local_path(context_dir))

    # Synthesize the trailing `CheckpointEvent`. By construction
    # (working.md §8a) the event for the latest committed checkpoint
    # is never in its own `events.json` — it's emitted after that
    # fire's host context was written. Rebuild it from the checkpoint
    # the resume restores, so the rehydrated transcript matches a live one.
    rehydrated_events = list(ctx.condensed_events)
    synthesized = _synthesize_trailing_checkpoint_event(checkpoint)
    # Constructing the event here stamps `current_span_id()` — the
    # *resuming* session's span, which lives outside the `prior_run`
    # wrap and would dangle the checkpoint under the current agent
    # instead of nesting it as a peer of the other restored checkpoints.
    synthesized.span_id = _checkpoint_parent_span_id(rehydrated_events)
    rehydrated_events.append(synthesized)

    rehydrated_events = materialize_pooled_events(
        rehydrated_events, ctx.msg_pool, ctx.call_pool
    )

    # Wrap the most-recent prior session's unwrapped checkpoint spans in
    # a new `prior_run` span before pushing — every prior
    # session ends up as a sibling wrap inside this attempt's events.
    # See `_wrap_prior_run` for the slicing + reparenting
    # mechanics.
    pushed_events = _wrap_prior_run(rehydrated_events, parent_span_id)

    return _HostHydrationResult(
        agent_state=ctx.agent_state,
        condensed_events=pushed_events,
        msg_pool=ctx.msg_pool,
        call_pool=ctx.call_pool,
        attachments=ctx.attachments,
        store=ctx.store,
        assistant_internal=ctx.assistant_internal,
        sample_runtime=ctx.sample_runtime,
    )


def _push_host_state(
    result: _HostHydrationResult,
    sample_root: str,
    latest_committed_id: int | None,
) -> _HostHydrationResult:
    """Push restored host state into loop-owned Transcript and Store."""
    ts = transcript()
    result.condensed_events = materialize_pooled_events(
        result.condensed_events,
        result.msg_pool,
        result.call_pool,
    )
    ts._extend_restored_events(
        result.condensed_events,
        result.attachments,
        notify_subscribers=True,
    )
    state = sample_state()
    if state is None:
        raise RuntimeError("_hydrate_host: no active sample state to populate Store")
    for key, value in result.store.items():
        state.store.set(key, value)

    _validate_resume_state(result.condensed_events, sample_root, latest_committed_id)
    return result


def _wrap_prior_run(events: list[Event], parent_span_id: str | None) -> list[Event]:
    """Wrap the trailing unwrapped checkpoint spans in a new ``prior_run`` span.

    The buffer stores the full cumulative transcript (``init`` /
    ``solvers`` / ``solver`` / ``agent`` structural spans plus setup
    execs), but a ``prior_run`` wrap should contain only checkpoint
    work — checkpoint spans as its direct children. We reproduce that by
    discarding the resumed session's structural scaffolding in two
    places:

    - A leading slice drops everything before the first
      checkpoint-related ``span_begin`` — an existing ``prior_run`` wrap
      (from an earlier resume) or this session's first ``checkpoint``
      span.
    - A tail slice drops the resumed session's own ancestor spans that
      sit between the last prior wrap and its first *new* checkpoint
      span. The cumulative buffer records seeded prior wraps *before*
      the live session's ancestor spans, so that scaffolding lands in
      the tail rather than ahead of the leading slice.

    Re-parenting fixes the stale parent ids the slices expose:

    - Surviving ``prior_run`` wraps in the head pointed at a prior
      session's (now-sliced) ``agent`` span; rewrite them to
      ``parent_span_id`` so they sit as siblings under the current span.
    - In the tail, a ``span_begin`` whose parent did not begin in the
      tail (the checkpoint spans) gets ``parent_id`` rewritten to the new
      wrap; any other event whose span did not begin in the tail
      (``CheckpointEvent``s, inter-checkpoint execs) gets ``span_id``
      rewritten to it. ``span_end`` events carry no ``parent_id`` and
      pass through unchanged.

    The new wrap's own ``parent_id`` is ``parent_span_id`` — the live
    span id captured at hydrate time — so the wrap nests under the
    current session's span rather than dangling at the transcript root.

    Wrap numbering (``checkpoint restore 1``, ``2``, …) is the count
    of existing wraps plus one, so each resume adds one numbered
    sibling.

    Timing: the wrap's ``timestamp`` defaults to *now* (resume time),
    not the prior session's run time. The wrap represents the act of
    rehydrating rather than the work being rehydrated; the contained
    checkpoint spans carry their original timestamps.
    """
    # Slice away the live session's scaffolding ahead of the first
    # `prior_run` wrap or `checkpoint` span.
    first_relevant = next(
        (
            i
            for i, e in enumerate(events)
            if isinstance(e, SpanBeginEvent) and e.type in ("prior_run", "checkpoint")
        ),
        None,
    )
    if first_relevant is None:
        # Degenerate resume with no checkpoint structure; leave the events
        # untouched and let `_validate_resume_state` surface the problem.
        return list(events)
    events = events[first_relevant:]

    prior_ids: set[str] = set()
    last_prior_end_idx = -1
    for i, e in enumerate(events):
        if isinstance(e, SpanBeginEvent) and e.type == "prior_run":
            prior_ids.add(e.id)
        elif isinstance(e, SpanEndEvent) and e.id in prior_ids:
            last_prior_end_idx = i

    # Re-parent surviving `prior_run` wraps onto the current session's span;
    # their stored `parent_id` pointed at the now-sliced prior `agent` span.
    head = [
        e.model_copy(update={"parent_id": parent_span_id})
        if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
        else e
        for e in events[: last_prior_end_idx + 1]
    ]
    tail = events[last_prior_end_idx + 1 :]

    # Slice the tail to its first *new* `checkpoint` span, dropping the
    # resumed session's own structural scaffolding (`init` / `solvers` /
    # `solver` / `agent` spans + setup execs). The new checkpoint span's
    # `parent_id` points at the (now-dropped) `agent` span; the
    # reparenting below rewrites it to the new wrap.
    first_new_ckpt = next(
        (
            i
            for i, e in enumerate(tail)
            if isinstance(e, SpanBeginEvent) and e.type == "checkpoint"
        ),
        None,
    )
    if first_new_ckpt is None:
        # No unwrapped checkpoint spans; nothing new to wrap this resume.
        return list(head)
    tail = tail[first_new_ckpt:]

    next_n = len(prior_ids) + 1
    wrap_id = shortuuid()
    wrap_begin = SpanBeginEvent(
        id=wrap_id,
        parent_id=parent_span_id,
        type="prior_run",
        name=f"checkpoint restore {next_n}",
    )
    wrap_end = SpanEndEvent(id=wrap_id)

    # Reparent tail events that point outside the tail so the UI nests them
    # inside the new wrap. Two cases:
    #
    # - `span_begin` whose parent didn't begin in the tail (in practice
    #   each prior session's `checkpoint N` span): rewrite `parent_id` to
    #   the wrap. Their original `parent_id` points at a span from the prior
    #   attempt's transcript (e.g. `react/agent`) that doesn't exist in
    #   this attempt.
    # - Other events whose span didn't begin in the tail (in practice
    #   `CheckpointEvent`s emitted between checkpoint spans): rewrite
    #   `span_id` to the wrap. Their original `span_id` came from the prior
    #   attempt's `_current_span_id` ContextVar at emit time — also stale.
    #
    # Matching by span id rather than nesting depth matters because a fire
    # inside a tool rotates checkpoint spans while the tool span is open, so
    # span events interleave and `checkpoint N+1` begins at depth 1.
    tail_span_ids = {e.id for e in tail if isinstance(e, SpanBeginEvent)}
    new_tail = [_reparent_into_wrap(e, tail_span_ids, wrap_id) for e in tail]

    return list(head) + [wrap_begin, *new_tail, wrap_end]


def _reparent_into_wrap(event: Event, tail_span_ids: set[str], wrap_id: str) -> Event:
    """Point ``event`` at the wrap if it references a span outside the tail."""
    if isinstance(event, SpanBeginEvent):
        return (
            event
            if event.parent_id in tail_span_ids
            else event.model_copy(update={"parent_id": wrap_id})
        )
    if isinstance(event, SpanEndEvent) or event.span_id in tail_span_ids:
        return event
    return event.model_copy(update={"span_id": wrap_id})


def _synthesize_trailing_checkpoint_event(checkpoint: Checkpoint) -> CheckpointEvent:
    """Reconstruct the `CheckpointEvent` for the checkpoint a resume restores.

    The live emit happens after `write_host_context` and therefore
    never lands in its own fire's `events.json`. On resume we rebuild
    the event from the checkpoint resume detection read, so the
    rehydrated transcript is indistinguishable from a live one — same
    content, same timestamp.
    """
    return CheckpointEvent.from_details(checkpoint).model_copy(
        update={"timestamp": checkpoint.created_at}
    )


def _checkpoint_parent_span_id(events: list[Event]) -> str | None:
    """Return the span the latest live fire stamped on its ``CheckpointEvent``.

    The fire ends the last ``checkpoint`` span in the firing task, so that
    span's ``SpanEndEvent`` carries the firing task's current span as its
    ``span_id``. If that is another span (the fire ran inside the caller's own
    ``span()``), return it. Otherwise (``span_id`` is the checkpoint span
    itself, or there is no end event) return the checkpoint span's parent.
    The innermost span still open at context-write time is not a substitute:
    a subagent span opened inside the checkpoint span can still be open when
    the checkpoint fires. ``None`` if there is no checkpoint span.
    """
    begin = next(
        (
            e
            for e in reversed(events)
            if isinstance(e, SpanBeginEvent) and e.type == "checkpoint"
        ),
        None,
    )
    if begin is None:
        return None
    end_span_id = next(
        (e.span_id for e in events if isinstance(e, SpanEndEvent) and e.id == begin.id),
        None,
    )
    return end_span_id if end_span_id not in (None, begin.id) else begin.parent_id


def _validate_resume_state(
    events: list[Event],
    sample_root: str,
    latest_committed_id: int | None,
) -> None:
    """Sanity-check the loaded events for the expected resume shape.

    Invariants checked (all raise ``RuntimeError`` on failure):

    - ``events.json`` is non-empty and starts with
      ``span_begin name="checkpoint restore 1" type="prior_run"``
      (the wrap synthesized at hydrate time).
    - Last event is a ``span_end`` (either the outermost wrap's end or
      a checkpoint's end if no wraps were synthesized).
    - Checkpoint spans open in commit order (``checkpoint 1``, ``2``,
      …, ``N``); failed-fire retry spans (a ``checkpoint K`` span that
      repeats before its ``CheckpointEvent K`` commits) are tolerated.
    - Each committed checkpoint has at least one preceding
      ``checkpoint K`` span_begin (retry spans repeat the name; this
      guard requires ≥ 1 such span before the matching
      ``CheckpointEvent K``).
    - ``prior_run`` wrap names are sequential
      (``checkpoint restore 1``, ``2``, …, ``M``).
    - Each ``span_begin`` (checkpoint or wrap) is paired with a
      matching ``span_end`` (by ``id``).
    - The number of committed checkpoints (one per ``CheckpointEvent``)
      equals ``latest_committed_id``; checkpoint *spans* may exceed this
      when failed-fire retry spans are present (a ``checkpoint K`` span
      repeated before its ``CheckpointEvent K`` commits).

    Runs by default while the checkpoint code stabilizes.
    """
    sample_dir = Path(local_path(sample_root))
    checkpoint_ids: list[int] = []
    for checkpoint_file in sample_dir.glob("ckpt-*.json"):
        filename_id = checkpoint_file_id(checkpoint_file.name)
        if filename_id is None:
            continue

        try:
            checkpoint = Checkpoint.model_validate_json(checkpoint_file.read_bytes())
        except (ValueError, OSError):
            continue
        if checkpoint.checkpoint_id != filename_id:
            raise RuntimeError(
                f"[hydrate.validate] checkpoint file id mismatch for "
                f"{checkpoint_file.name}: filename id {filename_id}, "
                f"content id {checkpoint.checkpoint_id}"
            )
        checkpoint_ids.append(filename_id)

    # Walk events: collect checkpoint + prior_run span_begins,
    # CheckpointEvents, and all span_ends (span_end has no type attr —
    # pair by id).
    checkpoint_begins: list[tuple[int, str, str]] = []  # (idx, name, id)
    wrap_begins: list[tuple[int, str, str]] = []  # (idx, name, id)
    checkpoint_events: list[tuple[int, int]] = []  # (idx, checkpoint_id)
    end_by_id: dict[str, int] = {}
    for i, e in enumerate(events):
        if isinstance(e, SpanBeginEvent):
            if e.type == "checkpoint":
                checkpoint_begins.append((i, e.name, e.id))
            elif e.type == "prior_run":
                wrap_begins.append((i, e.name, e.id))
        elif isinstance(e, SpanEndEvent):
            end_by_id[e.id] = i
        elif isinstance(e, CheckpointEvent):
            checkpoint_events.append((i, e.checkpoint_id))

    # --- assertions ---
    if not events:
        raise RuntimeError("[hydrate.validate] events.json is empty")
    if not checkpoint_begins:
        raise RuntimeError("[hydrate.validate] no checkpoint span_begin events found")
    if not wrap_begins:
        raise RuntimeError(
            "[hydrate.validate] no prior_run wrap found "
            "(expected at least one on resume)"
        )

    first = events[0]
    if not (
        isinstance(first, SpanBeginEvent)
        and first.type == "prior_run"
        and first.name == "checkpoint restore 1"
    ):
        raise RuntimeError(
            f"[hydrate.validate] events[0] not 'span_begin checkpoint restore 1': "
            f"{_event_label(first)}"
        )

    last = events[-1]
    if last.event != "span_end":
        raise RuntimeError(
            f"[hydrate.validate] events[-1] not 'span_end': {_event_label(last)}"
        )

    expected_wrap_names = [
        f"checkpoint restore {i + 1}" for i in range(len(wrap_begins))
    ]
    actual_wrap_names = [name for _, name, _ in wrap_begins]
    if actual_wrap_names != expected_wrap_names:
        raise RuntimeError(
            f"[hydrate.validate] prior_run wrap names not sequential. "
            f"expected {expected_wrap_names}, got {actual_wrap_names}"
        )

    unpaired_ckpt = [
        (idx, name, id_) for idx, name, id_ in checkpoint_begins if id_ not in end_by_id
    ]
    if unpaired_ckpt:
        raise RuntimeError(
            f"[hydrate.validate] {len(unpaired_ckpt)} unpaired checkpoint "
            f"span_begin(s): {unpaired_ckpt}"
        )
    unpaired_wrap = [
        (idx, name, id_) for idx, name, id_ in wrap_begins if id_ not in end_by_id
    ]
    if unpaired_wrap:
        raise RuntimeError(
            f"[hydrate.validate] {len(unpaired_wrap)} unpaired prior_run "
            f"wrap(s): {unpaired_wrap}"
        )

    # Checkpoint spans must open in commit order, tolerating retry spans
    # left by tolerated (non-fatal) capture failures: a failed fire commits
    # nothing but reopens the next span under the same `checkpoint K` name
    # (`_next_span_name` rescans committed ckpt-*.json), so `checkpoint K`
    # may legitimately repeat until `CheckpointEvent K` commits. Walk in
    # event order, tracking the in-progress (not-yet-committed) id.
    expected_in_progress = 1
    span_seen_for_current = False
    for e in events:
        if isinstance(e, SpanBeginEvent) and e.type == "checkpoint":
            if e.name != f"checkpoint {expected_in_progress}":
                raise RuntimeError(
                    f"[hydrate.validate] checkpoint span names not sequential. "
                    f"expected in-progress 'checkpoint {expected_in_progress}', "
                    f"got {e.name!r}"
                )
            span_seen_for_current = True
        elif isinstance(e, CheckpointEvent):
            if e.checkpoint_id != expected_in_progress:
                raise RuntimeError(
                    f"[hydrate.validate] CheckpointEvents not sequential. "
                    f"expected checkpoint {expected_in_progress}, got "
                    f"{e.checkpoint_id}"
                )
            if not span_seen_for_current:
                raise RuntimeError(
                    f"[hydrate.validate] CheckpointEvent {e.checkpoint_id} has no "
                    f"preceding 'checkpoint {e.checkpoint_id}' span_begin"
                )
            expected_in_progress += 1
            span_seen_for_current = False

    committed = expected_in_progress - 1
    expected_span_count = latest_committed_id if latest_committed_id is not None else 0
    if committed != expected_span_count:
        raise RuntimeError(
            f"[hydrate.validate] expected {expected_span_count} committed "
            f"checkpoints (per latest committed id {latest_committed_id}), "
            f"got {committed}"
        )

    expected_checkpoint_ids = list(range(1, expected_span_count + 1))
    if expected_span_count > 0 and expected_span_count not in checkpoint_ids:
        raise RuntimeError(
            f"[hydrate.validate] latest committed checkpoint file "
            f"ckpt-{expected_span_count:05d}.json is missing or unparseable"
        )

    if expected_span_count != len(checkpoint_events):
        raise RuntimeError(
            f"[hydrate.validate] expected {expected_span_count} CheckpointEvents "
            f"(one per committed checkpoint, with trailing one synthesized at "
            f"hydrate-time), got {len(checkpoint_events)}"
        )

    actual_event_ids = [ckpt_id for _, ckpt_id in checkpoint_events]
    if actual_event_ids != expected_checkpoint_ids:
        raise RuntimeError(
            f"[hydrate.validate] CheckpointEvent checkpoint_id sequence "
            f"mismatch. expected {expected_checkpoint_ids}, "
            f"got {actual_event_ids}"
        )


def _event_label(e: Event) -> str:
    """Compact one-line label for an event (debug logging only).

    Adds a discriminator-adjacent field where one carries useful info:
    sandbox action, span name+type, tool function, model name, etc.
    """
    base = e.event
    detail: str | None = None
    if base == "sandbox":
        detail = getattr(e, "action", None)
    elif base in ("span_begin", "span_end"):
        name = getattr(e, "name", None)
        type_ = getattr(e, "type", None)
        detail = f"{name}/{type_}" if type_ else name
    elif base == "step":
        action = getattr(e, "action", None)
        type_ = getattr(e, "type", None)
        detail = f"{action}/{type_}" if type_ else action
    elif base == "tool":
        detail = getattr(e, "function", None)
    elif base == "model":
        detail = getattr(e, "model", None)
    elif base == "subtask":
        detail = getattr(e, "name", None)
    elif base in ("compaction", "sample_limit"):
        detail = getattr(e, "type", None)
    elif base == "logger":
        detail = getattr(e, "level", None)
    elif base == "score_edit":
        detail = getattr(e, "score_name", None)
    elif base == "info":
        detail = getattr(e, "source", None)
    return f"{base}:{detail}" if detail else base
