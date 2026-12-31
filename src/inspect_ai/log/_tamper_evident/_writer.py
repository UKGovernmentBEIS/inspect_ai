"""Writes an eval's records, and a rescore's, to the tamper-evident store.

Tamper-evident logs. A sample writes at each
boundary (before each generate request, before each stage of tool calls,
and at sample end) and waits until the store confirms the write. A rescore
writes one record per sample once its scorers finish.
"""

import os
import secrets
from collections.abc import Iterable, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Literal

import anyio
from pydantic import BaseModel
from shortuuid import uuid

from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.json import to_json_safe
from inspect_ai.event import Event, InfoEvent
from inspect_ai.log._log import EvalResults, EvalStats, EvalStatus
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.buffer.types import BufferRows
from inspect_ai.scorer._metric import SampleScore

from ._lineage import CheckpointLineage, ResumeProblem
from ._records import (
    CHECKPOINT,
    CLOSING,
    RESCORES,
    RESUME,
    START,
    CheckpointRecord,
    EvalClosingRecord,
    RescoreClosingRecord,
    RescoreMarker,
    RescoreRef,
    RescoreSampleRecord,
    RescoreStartRecord,
    ResumeRecord,
    SampleAttemptRef,
    SampleClosingRecord,
    SampleRecord,
    StartRecord,
)
from ._store import (
    TamperEvidentStore,
    TamperEvidentStoreError,
    put,
    put_start_and_check,
    sample_key_part,
)
from ._supported import check_supported

if TYPE_CHECKING:
    from inspect_ai.tool._mcp._tools_bridge import BridgedToolsSpec


_RESUME_PROBLEMS: dict[ResumeProblem, str] = {
    "mismatch": "no checkpoint this run wrote or restored has its digest "
    "(the checkpoint was changed)",
    "rollback": "a later checkpoint this run committed was passed over "
    "(an older checkpoint was restored)",
    "unknown": "its checkpoints cannot be checked",
}


def _body(record: BaseModel) -> bytes:
    return to_json_safe(record, indent=None)


class EvalRecordWriter:
    """One eval's writes. Holds the eval's nonce, which exists only in memory."""

    def __init__(
        self,
        store: TamperEvidentStore,
        eval_id: str,
        nonce: str,
        lineage: CheckpointLineage | None = None,
    ) -> None:
        self.store = store
        self.eval_id = eval_id
        self.nonce = nonce
        self.lineage = lineage or CheckpointLineage()
        """The checkpoints this eval's ``TaskLogger`` wrote or restored."""
        self._attempts: list[SampleAttemptRef] = []

    @classmethod
    async def start(
        cls,
        store: TamperEvidentStore,
        eval_id: str,
        prior_eval_id: str | None = None,
        lineage: CheckpointLineage | None = None,
    ) -> "EvalRecordWriter":
        """Write the start record and check the store's settings.

        ``prior_eval_id`` is the eval a retry reuses samples from.
        ``lineage`` is the ``TaskLogger``'s, kept across its task retries.
        """
        writer = cls(store, eval_id, secrets.token_hex(32), lineage)
        await put_start_and_check(
            store,
            f"{eval_id}/{START}",
            _body(
                StartRecord(
                    eval_id=eval_id,
                    nonce=writer.nonce,
                    prior_eval_id=prior_eval_id,
                )
            ),
        )
        return writer

    def sample_writer(
        self,
        buffer_db: SampleBufferDatabase,
        sample_id: str | int,
        epoch: int,
        attempt: int,
    ) -> "SampleRecordWriter":
        ref = SampleAttemptRef(sample_id=sample_id, epoch=epoch, attempt=attempt)
        self._attempts.append(ref)
        return SampleRecordWriter(self, buffer_db, ref)

    async def close(
        self,
        status: EvalStatus,
        stats: EvalStats,
        results: EvalResults | None,
        logged: Iterable[tuple[str | int, int]],
    ) -> None:
        """Write the eval closing record.

        ``logged`` is each ``(sample_id, epoch)`` in the .eval file at finish.
        """
        await put(
            self.store,
            f"{self.eval_id}/{CLOSING}",
            _body(
                EvalClosingRecord(
                    eval_id=self.eval_id,
                    nonce=self.nonce,
                    status=status,
                    stats=stats,
                    results=results,
                    samples=self._attempts,
                    logged=sorted(sample_key_part(id, epoch) for id, epoch in logged),
                )
            ),
        )


class SampleRecordWriter:
    """One sample attempt's writes, in one sequence.

    Each write takes every buffer row the sample inserted since the previous
    write, whichever agent or sub-agent recorded it, and the next sequence
    number. Nothing awaits between reading the rows and taking the number,
    so numbers follow row order without a lock. The put runs after that, so
    sub-agents' puts overlap, and each boundary then waits until every
    record numbered up to its own is confirmed.
    """

    def __init__(
        self,
        eval_writer: EvalRecordWriter,
        buffer_db: SampleBufferDatabase,
        ref: SampleAttemptRef,
    ) -> None:
        self._eval = eval_writer
        self._buffer_db = buffer_db
        self._ref = ref
        # rows from an earlier attempt (removed on retry) are not this one's
        self._marks = buffer_db.sample_row_marks(ref.sample_id, ref.epoch)
        self._seq = 0
        self._checkpoints = 0
        # the checkpoint this attempt's resume record names, once stored
        self._resumed: tuple[int, str] | None = None
        # puts not yet confirmed, by sequence number
        self._unconfirmed: dict[int, anyio.Event] = {}
        self._failure: Exception | None = None

    @property
    def failed(self) -> bool:
        """Whether a write has failed (``close()`` then raises the failure)."""
        return self._failure is not None

    def check_supported(
        self,
        *,
        bridged_tools: "Sequence[BridgedToolsSpec] | None" = None,
        in_process_bridge: bool = False,
    ) -> None:
        """Refuse a setup that starts inside the sample, as `check_supported()` does.

        The refusal is kept as a failed write is, so the eval stops with it,
        whatever `fail_on_error`, `continue_on_fail`, `score_on_error` and
        `retry_on_error` say. The sample is not retried or logged, and it is
        scored only if the solver caught the error. A task retry runs the
        eval again, and the bridge refuses it again.

        Raises:
           PrerequisiteError: The setup is not supported.
        """
        try:
            check_supported(
                bridged_tools=bridged_tools, in_process_bridge=in_process_bridge
            )
        except PrerequisiteError as ex:
            self._failure = self._failure or ex
            raise

    def _raise_if_failed(self) -> None:
        if self._failure is not None:
            raise self._failure

    async def write(self) -> None:
        """Store the rows recorded since the last write, and wait for the store."""
        self._raise_if_failed()
        rows, marks = self._buffer_db.sample_rows_after(
            self._ref.sample_id, self._ref.epoch, self._marks
        )
        seq = None
        if not rows.empty():
            self._seq, self._marks = self._seq + 1, marks
            seq = self._seq
            self._unconfirmed[seq] = anyio.Event()
        earlier = list(self._unconfirmed.values())
        if seq is not None:
            await self._put(seq, rows)
        for confirmed in earlier:
            await confirmed.wait()
        self._raise_if_failed()

    async def _put(self, seq: int, rows: BufferRows) -> None:
        record = SampleRecord(
            eval_id=self._eval.eval_id,
            nonce=self._eval.nonce,
            sample=self._ref,
            seq=seq,
            rows=rows,
        )
        try:
            await self._put_kept(str(seq), record)
        finally:
            self._unconfirmed.pop(seq).set()

    async def _put_kept(self, last: str, record: BaseModel) -> None:
        """Put one of the attempt's records; a failure is kept, so the eval stops.

        Shielded: a cancel already pending would otherwise stop the put
        before it starts, after its key was taken, and the cancelled sample
        could not then write its closing record.
        """
        try:
            with anyio.CancelScope(shield=True):
                await put(
                    self._eval.store,
                    self._ref.key(self._eval.eval_id, last),
                    _body(record),
                )
        except BaseException as ex:
            self._failure = self._failure or TamperEvidentStoreError(
                f"An earlier write to the tamper-evident store failed for this sample: {ex}"
            )
            raise

    @property
    def _sample(self) -> str:
        return sample_key_part(self._ref.sample_id, self._ref.epoch)

    async def checkpoint(
        self, checkpoint_id: int, digest: str, host_snapshot_id: str
    ) -> None:
        """Record a checkpoint before its commit, and wait for the store.

        Raises:
           TamperEvidentStoreError: The write failed (or an earlier one did).
        """
        self._raise_if_failed()
        self._checkpoints += 1
        await self._put_kept(
            f"{CHECKPOINT}-{self._checkpoints}",
            CheckpointRecord(
                eval_id=self._eval.eval_id,
                nonce=self._eval.nonce,
                sample=self._ref,
                number=self._checkpoints,
                checkpoint_id=checkpoint_id,
                digest=digest,
                host_snapshot_id=host_snapshot_id,
            ),
        )
        self._eval.lineage.written(
            self._sample, checkpoint_id, digest, host_snapshot_id
        )

    async def committed(self, checkpoint_id: int, host_snapshot_id: str) -> None:
        """Store the events since the last write, with the commit's ``CheckpointEvent``.

        That stored event confirms the commit for the checker. Call it right
        after the commit, so the window in which a rollback past this
        checkpoint goes unreported ends with this write.
        """
        self._eval.lineage.committed(self._sample, checkpoint_id, host_snapshot_id)
        await self.write()

    async def resume(self, checkpoint_id: int, digest: str) -> None:
        """Record the checkpoint a resume restores, before anything is restored.

        A sample this eval's ``TaskLogger`` wrote or restored is checked
        against those checkpoints first (``CheckpointLineage``). A checkpoint
        that fails stays out of the lineage, so each retry stops again.
        The same checkpoint selected again in the attempt (the agent enters
        the checkpointer again after a failed hydrate) is not written again.

        Raises:
           TamperEvidentStoreError: The checkpoint fails the check (kept as a
              failed write: the sample is not retried, and the eval stops),
              or the write failed.
        """
        self._raise_if_failed()
        if self._resumed == (checkpoint_id, digest):
            return
        problem = self._eval.lineage.check(self._sample, checkpoint_id, digest)
        await self._put_kept(
            RESUME,
            ResumeRecord(
                eval_id=self._eval.eval_id,
                nonce=self._eval.nonce,
                sample=self._ref,
                checkpoint_id=checkpoint_id,
                digest=digest,
            ),
        )
        if problem is not None:
            self._failure = self._failure or TamperEvidentStoreError(
                f"Refused to resume sample {self._ref.sample_id} epoch "
                f"{self._ref.epoch} from checkpoint {checkpoint_id}: "
                f"{_RESUME_PROBLEMS[problem]}."
            )
            raise self._failure
        self._resumed = (checkpoint_id, digest)
        self._eval.lineage.restored(self._sample, checkpoint_id, digest)

    async def close(self, scores: dict[str, SampleScore]) -> None:
        """Write the last rows and the closing record.

        Raises the failure of an earlier write, even one a solver caught, and
        writes nothing: the sample is not logged, which stops the eval, and
        the missing closing record shows the attempt was cut short.
        """
        await self.write()
        await put(
            self._eval.store,
            self._ref.key(self._eval.eval_id, CLOSING),
            _body(
                SampleClosingRecord(
                    eval_id=self._eval.eval_id,
                    nonce=self._eval.nonce,
                    sample=self._ref,
                    records=self._seq,
                    scores=scores,
                )
            ),
        )


RESCORE_NONCE_ENV = "INSPECT_TAMPER_EVIDENT_NONCE"
"""The eval's nonce, which a rescore of a tamper-evident log writes in each record.

From the environment only, never a CLI argument, so it is not in shell
history or process listings. ``inspect log tamper-check --nonce`` reads it from the
store.
"""


def rescore_nonce() -> str:
    """The eval's nonce from ``RESCORE_NONCE_ENV`` (required to rescore with a store)."""
    nonce = os.environ.get(RESCORE_NONCE_ENV)
    if not nonce:
        raise PrerequisiteError(
            f"Rescoring with a tamper-evident store requires the eval's nonce in "
            f"the {RESCORE_NONCE_ENV} environment variable. Read it with "
            "`inspect log tamper-check --nonce <eval-id> --store <store>`, using the "
            "checker's credentials."
        )
    return nonce


class RescoreRecordWriter:
    """One rescore's writes, with the eval's nonce (only in memory)."""

    def __init__(self, store: TamperEvidentStore, ref: RescoreRef, nonce: str) -> None:
        self.store = store
        self.ref = ref
        self.nonce = nonce

    @classmethod
    async def start(
        cls,
        store: TamperEvidentStore,
        eval_id: str,
        nonce: str,
        action: Literal["append", "overwrite"],
    ) -> "RescoreRecordWriter":
        """Write the start record and check the store's settings, as an eval does."""
        writer = cls(store, RescoreRef(eval_id=eval_id, rescore_id=uuid()), nonce)
        await put_start_and_check(
            store,
            writer._key(START),
            _body(
                RescoreStartRecord(
                    eval_id=writer.ref.eval_id,
                    rescore_id=writer.ref.rescore_id,
                    nonce=writer.nonce,
                    action=action,
                )
            ),
        )
        return writer

    def _key(self, last: str) -> str:
        return f"{RESCORES}/{self.ref.eval_id}/{self.ref.rescore_id}/{last}"

    def marker(self, latest: RescoreMarker | None) -> InfoEvent:
        """The info event that names this rescore in a sample's new scorer events.

        Args:
            latest: The marker of the sample's latest rescore before this one.
        """
        return RescoreMarker(
            rescore=self.ref,
            chain_length=(latest.chain_length if latest else 0) + 1,
        ).event()

    async def write_sample(
        self,
        sample_id: str | int,
        epoch: int,
        built_on: RescoreRef | None,
        scores: dict[str, SampleScore],
        events: list[Event],
    ) -> None:
        await put(
            self.store,
            self._key(sample_key_part(sample_id, epoch)),
            _body(
                RescoreSampleRecord(
                    eval_id=self.ref.eval_id,
                    rescore_id=self.ref.rescore_id,
                    nonce=self.nonce,
                    sample_id=sample_id,
                    epoch=epoch,
                    built_on=built_on,
                    scores=scores,
                    events=events,
                )
            ),
        )

    async def close(self, results: EvalResults | None) -> None:
        await put(
            self.store,
            self._key(CLOSING),
            _body(
                RescoreClosingRecord(
                    eval_id=self.ref.eval_id,
                    rescore_id=self.ref.rescore_id,
                    nonce=self.nonce,
                    results=results,
                )
            ),
        )


_sample_writer: ContextVar[SampleRecordWriter | None] = ContextVar(
    "_tamper_evident_sample_writer", default=None
)


def init_sample_record_writer(writer: SampleRecordWriter | None) -> None:
    _sample_writer.set(writer)


def sample_record_writer() -> SampleRecordWriter | None:
    """The current sample's writer (None without a store)."""
    return _sample_writer.get()


async def store_boundary() -> None:
    """Write the current sample's new events at a boundary (no-op without a store)."""
    writer = _sample_writer.get()
    if writer is not None:
        await writer.write()
