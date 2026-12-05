"""The ``SandboxSnapshotStrategy`` Protocol and its supporting types.

See ``design/checkpoint-snapshot-strategy.md`` §3–§4 for the full
contract. The short form: a strategy captures and restores one
sandbox's bulk state for checkpointing, honoring these guarantees:

- **Durable before commit (§4.1)**: when ``snapshot()`` returns,
  everything needed to restore that snapshot exists under the
  strategy's storage area at the sample root (the core ships the
  storage area to a remote destination, together with the checkpoint
  file shipped last, at the end of each fire).
- **Interruption tolerance (§4.2)**: partial state from an interrupted
  ``snapshot()`` must not break the next ``snapshot()`` on the same
  live sample, and must be invisible after resume once
  ``discard_orphans`` runs.
- **Restore into a fresh sandbox (§4.3)**: ``restore()`` receives a
  fresh sandbox and must leave the captured paths byte-identical to
  capture time at their original absolute paths.
- **Storage areas travel verbatim (§4.5)**: the core carries a
  strategy's storage area across retry attempts as an opaque file
  tree (the retry startup copy — see ``_resume_copy``), so a strategy
  never copies prior-attempt state itself and must keep everything a
  restore needs inside its storage area.
- **Security (§4.6)**: sandbox-supplied bytes and metadata remain
  untrusted after transfer checks. Strategies limit host writes and
  transfer size; restic also prevents replacement of existing repository
  files and checks whether the snapshot id was newly received. None of
  these checks authenticates the captured state. Root-only tooling and
  staging protect against an unprivileged agent, not one controlling
  sandbox root. Secrets reach the sandbox via per-exec environment
  variables, which also do not hide them from sandbox root. A restore
  is scoped to this attempt's capture roots and structurally validated
  on the host before any byte enters the sandbox (``_restore_scope``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple, Protocol

from inspect_ai.util._sandbox.environment import SandboxEnvironment

from .._layout.schemas import Checkpoint, SnapshotDetails
from ..config import DEFAULT_MAX_SANDBOX_SNAPSHOT_BYTES
from ..sandbox_paths import SandboxBackupPaths

DEFAULT_STRATEGY_NAME = "restic-incremental"
"""Strategy recorded implicitly by pre-strategy checkpoint dirs.

A ``SnapshotDetails`` without a ``strategy`` field (and a sample dir
without a strategy pin) predates pluggable strategies, when restic was
the only implementation."""


@dataclass(frozen=True)
class SnapshotContext:
    """Per-(sandbox, attempt) context the core provides to every strategy call.

    Frozen per attempt; constructed by the core during hydration.
    """

    sandbox_name: str
    """Name of the sandbox this strategy instance captures."""

    storage_dir: str
    """The strategy's storage area — a host-local directory under the
    sample root owned entirely by the strategy; the core never reads
    inside it, and ships it verbatim to remote destinations."""

    storage_subpath: str
    """``storage_dir`` relative to the sample root (the same relative
    path locates the storage area at the destination and in prior
    attempts' sample dirs)."""

    secret: str
    """Per-sample capture secret (today's restic password). Must reach
    the sandbox only via per-exec environment variables."""

    resuming: bool
    """Whether this attempt resumes a prior attempt's checkpoints."""

    max_snapshot_bytes: int = DEFAULT_MAX_SANDBOX_SNAPSHOT_BYTES
    """Hard cap on the bytes one ``snapshot()`` may copy out of the
    sandbox (``CheckpointConfig.max_sandbox_snapshot_bytes``). The
    strategy enforces it host-side against bytes actually read — never
    against a sandbox-reported size alone — and raises when exceeded."""

    from_source: bool = False
    """Whether this resume starts from a checkpoint copied from another
    eval's sample (a checkpoint source). The storage area then also holds
    the data of the source's later checkpoints, which ``discard_orphans``
    must delete along with their snapshots."""


@dataclass(frozen=True)
class CommittedSnapshot:
    """One sandbox's snapshot record from a committed checkpoint file."""

    checkpoint_id: int
    """The committed checkpoint's ordinal (``ckpt-NNNNN.json``)."""

    details: SnapshotDetails
    """The strategy's recorded details for this sandbox at that checkpoint."""


def committed_snapshots_for(
    checkpoints: Sequence[Checkpoint], sandbox_name: str
) -> list[CommittedSnapshot]:
    """One sandbox's snapshot records across committed checkpoints, in order.

    Checkpoints that record nothing for ``sandbox_name`` are skipped;
    ``checkpoints`` is expected in ascending checkpoint-id order (as
    ``scan_committed_checkpoints`` returns it).
    """
    return [
        CommittedSnapshot(
            checkpoint_id=checkpoint.checkpoint_id,
            details=checkpoint.sandboxes[sandbox_name],
        )
        for checkpoint in checkpoints
        if sandbox_name in checkpoint.sandboxes
    ]


class SandboxSnapshotStrategy(Protocol):
    """Captures and restores one sandbox's bulk state for checkpointing.

    One instance per (sandbox, attempt), constructed by the core at
    hydration. See the module docstring for the contract each method
    must honor and the design doc for the full guarantees.

    Implementations should derive from this Protocol explicitly (it is
    subclassable) so the type checker verifies their signatures against
    the contract.
    """

    name: str
    """Stable strategy identity.

    Recorded in checkpoint files and the per-sample strategy pin
    (§4.7).
    """

    async def setup(self, env: SandboxEnvironment, ctx: SnapshotContext) -> None:
        """Provision a new sandbox instance (fresh sample *and* resume).

        Called before any other method that touches the sandbox: inject
        tooling (for restic, this is where the restic binary is
        installed into the sandbox); when ``ctx.resuming`` is false,
        also initialize fresh strategy state (restic: init the
        in-sandbox repo). On resume the core has already deleted every
        symlink the image ships under a capture root, so tooling placed
        under one (``/root/.cache/inspect`` when the default user is
        root) lands in real directories.
        """
        ...

    async def snapshot(
        self,
        env: SandboxEnvironment,
        paths: SandboxBackupPaths,
        checkpoint_id: int,
        ctx: SnapshotContext,
    ) -> SnapshotDetails:
        """Capture ``paths``; complete under the storage area on return.

        Raise (with context) on failure — the core's
        ``max_consecutive_failures`` handling decides whether the
        sample continues.
        """
        ...

    async def restore(
        self,
        env: SandboxEnvironment,
        paths: SandboxBackupPaths,
        ref: SnapshotDetails,
        ctx: SnapshotContext,
    ) -> None:
        """Materialize the latest committed snapshot into a fresh sandbox.

        ``ref`` is that snapshot's details from the latest committed
        checkpoint file (the core refuses to resume a sandbox no
        committed checkpoint records). ``paths`` is *this attempt's*
        resolved capture set: the only paths the restore may write at or
        under. The snapshot is untrusted data, so before any of it enters
        the sandbox the strategy must list it on the host and reject any
        node outside ``paths.include`` (directories on the way to a root
        excepted), any node that is not a regular file, directory,
        symlink, or hard link whose target is under a root, and any
        regular file with a setuid/setgid/sticky mode — see
        ``_restore_scope`` — then restore each root individually so
        nothing above it is touched. May assume ``setup`` and
        ``discard_orphans`` ran first, that the storage area holds the
        prior attempt's state (the core copied it there before this
        attempt started), and that no symlink the image shipped under a
        root remains in the sandbox (the core deleted them before
        ``setup``, so neither the strategy's own state nor a restored
        node is written through one).
        """
        ...

    async def discard_orphans(
        self, committed: Sequence[CommittedSnapshot], ctx: SnapshotContext
    ) -> None:
        """Drop every snapshot not recorded in ``committed``.

        ``committed`` lists this sandbox's snapshot record from every
        committed checkpoint file, in checkpoint order (never empty:
        the core only calls this when a committed checkpoint exists).
        Orphans come from fires that completed their capture but never
        committed a checkpoint file — and, for a captured-state format
        the sandbox itself writes into, from anything the sandbox
        planted that no checkpoint file acknowledges. Must raise if the
        latest committed record's snapshot is absent from the adopted
        storage area (the state ``restore`` is about to materialize).
        With ``ctx.from_source``, also delete every byte of stored data
        that only the dropped snapshots reference, before ``restore``
        sends anything into the sandbox. For a remote destination the
        core mirrors whatever the pull brought in and this call removed,
        and with ``ctx.from_source`` first ships what it added.
        """
        ...


class SandboxSnapshotSession(NamedTuple):
    """One sandbox's live snapshot machinery for the current attempt."""

    strategy: SandboxSnapshotStrategy
    context: SnapshotContext
    paths: SandboxBackupPaths


def snapshot_strategy_name(details: SnapshotDetails) -> str:
    """The strategy that wrote ``details``.

    The ``strategy`` field rides as an ``extra="allow"`` extra rather
    than a declared schema field (the design's compat rule: absent ⇒
    ``restic-incremental``, so pre-strategy checkpoint files parse
    unchanged and the public log/event schema is unaffected).
    """
    extra = details.model_extra or {}
    name = extra.get("strategy")
    return name if isinstance(name, str) else DEFAULT_STRATEGY_NAME
