"""Records in the tamper-evident store and their keys.

Tamper-evident logs. Keys, under the store prefix:

    <eval-id>/start
    <eval-id>/closing
    <eval-id>/<sample-id>.<epoch>/<attempt>/<sequence-number>
    <eval-id>/<sample-id>.<epoch>/<attempt>/closing
    <eval-id>/<sample-id>.<epoch>/<attempt>/checkpoint-<number>
    <eval-id>/<sample-id>.<epoch>/<attempt>/resume
    rescores/<eval-id>/<rescore-id>/start
    rescores/<eval-id>/<rescore-id>/<sample-id>.<epoch>
    rescores/<eval-id>/<rescore-id>/closing
"""

from typing import Literal, Sequence

from pydantic import BaseModel, ValidationError

from inspect_ai.event import Event, InfoEvent
from inspect_ai.log._log import EvalResults, EvalStats, EvalStatus
from inspect_ai.log._recorders.buffer.types import BufferRows
from inspect_ai.scorer._metric import SampleScore

from ._store import sample_key_part

START = "start"
CLOSING = "closing"
CHECKPOINT = "checkpoint"
RESUME = "resume"
RESCORES = "rescores"
RESCORE_MARKER_SOURCE = "tamper_evident_rescore"
STORE_VERSION = 2
"""The store format version each record holds. The checker reads every
version from 1 to this one (a store can hold records of several), and
stops at a later one."""


class _StoreRecord(BaseModel):
    version: int = STORE_VERSION


class SampleAttemptRef(BaseModel):
    sample_id: str | int
    epoch: int
    attempt: int

    def key(self, eval_id: str, last: str) -> str:
        return (
            f"{eval_id}/{sample_key_part(self.sample_id, self.epoch)}/"
            f"{self.attempt}/{last}"
        )


class StartRecord(_StoreRecord):
    type: Literal["start"] = "start"
    eval_id: str
    nonce: str
    prior_eval_id: str | None = None
    """The eval a retry reuses samples from (itself a retry, possibly).

    Each reused sample has no records under this eval.
    """


class SampleRecord(_StoreRecord):
    """The sample buffer's rows inserted since the attempt's previous record."""

    type: Literal["sample"] = "sample"
    eval_id: str
    nonce: str
    sample: SampleAttemptRef
    seq: int
    rows: BufferRows


class SampleClosingRecord(_StoreRecord):
    type: Literal["sample_closing"] = "sample_closing"
    eval_id: str
    nonce: str
    sample: SampleAttemptRef
    records: int
    """Number of sample records the attempt wrote."""
    scores: dict[str, SampleScore]


class CheckpointRecord(_StoreRecord):
    """A checkpoint the attempt is about to commit (written before the commit)."""

    type: Literal["checkpoint"] = "checkpoint"
    eval_id: str
    nonce: str
    sample: SampleAttemptRef
    number: int
    """1, 2, ... in the attempt (a checkpoint id can repeat after a torn fire)."""
    checkpoint_id: int
    digest: str
    """SHA-256 (hex) of the checkpoint file's bytes."""
    host_snapshot_id: str
    """The host snapshot the checkpoint names. The attempt's own
    ``CheckpointEvent`` with this id and ``checkpoint_id`` confirms the
    commit."""


class ResumeRecord(_StoreRecord):
    """The checkpoint a resume restores (written before anything is restored)."""

    type: Literal["resume"] = "resume"
    eval_id: str
    nonce: str
    sample: SampleAttemptRef
    checkpoint_id: int
    digest: str
    """SHA-256 (hex) of the checkpoint file's bytes, as the resume read them."""


class EvalClosingRecord(_StoreRecord):
    type: Literal["eval_closing"] = "eval_closing"
    eval_id: str
    nonce: str
    status: EvalStatus
    stats: EvalStats
    results: EvalResults | None = None
    samples: list[SampleAttemptRef]
    """Every sample attempt the eval started."""
    logged: list[str]
    """``<sample-id>.<epoch>`` of each sample in the .eval file at finish."""


class RescoreRef(BaseModel, frozen=True):
    eval_id: str
    """The eval id of the .eval file that was rescored."""
    rescore_id: str


class RescoreMarker(BaseModel):
    """Data of the info event a rescore adds to each sample's new scorer events.

    Names the rescore, so a rescored .eval file says which rescores to apply
    to the original run, without a change to the log schema.
    """

    rescore: RescoreRef
    chain_length: int
    """The number of rescores in the sample's chain, this one included."""

    def event(self) -> InfoEvent:
        return InfoEvent(source=RESCORE_MARKER_SOURCE, data=self.model_dump())


def latest_marker(events: Sequence[Event]) -> RescoreMarker | None:
    """The marker of the sample's latest rescore, if any.

    The one with the longest chain: event order does not say in a log that an
    earlier release appended to, as that append left its events under the
    old scorers span with the span ids of the dropped new one, which a later
    overwrite does not remove. A marker that is not valid is skipped; the
    event comparison reports it.
    """

    def marker(event: Event) -> RescoreMarker | None:
        if not (isinstance(event, InfoEvent) and event.source == RESCORE_MARKER_SOURCE):
            return None
        try:
            return RescoreMarker.model_validate(event.data)
        except ValidationError:
            return None

    return max(
        filter(None, map(marker, events)),
        key=lambda m: m.chain_length,
        default=None,
    )


class RescoreStartRecord(_StoreRecord):
    type: Literal["rescore_start"] = "rescore_start"
    eval_id: str
    rescore_id: str
    nonce: str
    action: Literal["append", "overwrite"]


class RescoreSampleRecord(_StoreRecord):
    """One sample's new scores and the events the scorers added."""

    type: Literal["rescore_sample"] = "rescore_sample"
    eval_id: str
    rescore_id: str
    nonce: str
    sample_id: str | int
    epoch: int
    built_on: RescoreRef | None = None
    """The sample's latest rescore before this one (None: the original run)."""
    scores: dict[str, SampleScore]
    events: list[Event]
    """With attachments resolved."""


class RescoreClosingRecord(_StoreRecord):
    type: Literal["rescore_closing"] = "rescore_closing"
    eval_id: str
    rescore_id: str
    nonce: str
    results: EvalResults | None = None
