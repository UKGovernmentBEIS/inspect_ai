"""Records in the tamper-evident store and their keys.

Tamper-evident logs. Keys, under the store prefix:

    <eval-id>/start
    <eval-id>/closing
    <eval-id>/<sample-id>.<epoch>/<attempt>/<sequence-number>
    <eval-id>/<sample-id>.<epoch>/<attempt>/closing
"""

from typing import Literal

from pydantic import BaseModel

from inspect_ai.log._log import EvalResults, EvalStats, EvalStatus
from inspect_ai.log._recorders.buffer.types import BufferRows
from inspect_ai.scorer._metric import SampleScore

from ._store import sample_key_part

START = "start"
CLOSING = "closing"
STORE_VERSION = 1
"""The store format version each record holds. The validator reads every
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
