"""What a sidecar did over a sample's final attempt, for `EvalSample.sentinel_stats`.

The counts are the sidecar's, from `sample_result`, which Inspect asks for at each copy of monitor state: before each scoring, and when it saves a failed sample. The model calls are Inspect's own count of the calls it sent through the sidecar.
"""

from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from inspect_ai.event._sentinel import SentinelAction, SentinelStage
from inspect_ai.log._sentinel_stats import (
    SentinelHumanReviewCounts,
    SentinelRemoteStats,
    SentinelStats,
    SentinelStepCounts,
)

if TYPE_CHECKING:
    from ._endpoint import Sidecar

_Count = Annotated[int, Field(ge=0)]

UNRECORDED = frozenset({"unknown", "dropped"})
"""What the sidecar says of its records of a call it keeps no record of: it never saw the call, refused it before keeping anything, or has forgotten it."""


class _WireStepCounts(BaseModel):
    model_config = ConfigDict(strict=True)

    total: _Count
    judged: _Count
    unjudged: dict[str, _Count] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _adds_up(self) -> "_WireStepCounts":
        # a step whose outcome isn't known yet is in the total alone
        if self.judged + sum(self.unjudged.values()) > self.total:
            raise ValueError("more steps ended than reached the sentinel")
        return self


class _WireReviewCounts(BaseModel):
    model_config = ConfigDict(strict=True)

    total: _Count
    answered: _Count
    timed_out: _Count
    cancelled: dict[str, _Count] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _adds_up(self) -> "_WireReviewCounts":
        # a question still open is in the total alone
        ended = self.answered + self.timed_out + sum(self.cancelled.values())
        if ended > self.total:
            raise ValueError("more questions ended than were asked")
        return self


class _WireTotals(BaseModel):
    model_config = ConfigDict(strict=True)

    steps: dict[SentinelStage, _WireStepCounts]
    actions: dict[SentinelAction, _Count] | None = None
    human_reviews: _WireReviewCounts | None = None

    @model_validator(mode="after")
    def _adds_up(self) -> "_WireTotals":
        # a judged step takes one decision, or none
        judged = sum(counts.judged for counts in self.steps.values())
        if sum((self.actions or {}).values()) > judged:
            raise ValueError("more decisions were taken than steps judged")
        return self


class SampleTotals(NamedTuple):
    """What the sentinel did over the sample's attempt, as `sample_result` added it up."""

    steps: dict[SentinelStage, SentinelStepCounts]
    actions: dict[SentinelAction, int] | None
    human_reviews: SentinelHumanReviewCounts | None


def parse_sample_totals(result: dict[str, object]) -> SampleTotals | str:
    """The totals in a `sample_result` answer, or why there are none.

    A sidecar from before step 21 sends none. Totals this Inspect can't read, as with a stage or an action it doesn't know, or that don't add up, are never taken for other counts, so the sample's counts are then unavailable.
    """
    if "steps" not in result:
        return "the sidecar sent no counts, as an older sidecar doesn't"
    try:
        totals = _WireTotals.model_validate(
            {
                name: result[name]
                for name in ("steps", "actions", "human_reviews")
                if result.get(name) is not None
            }
        )
    except ValidationError:
        return "the sidecar's counts can't be read"
    reviews = totals.human_reviews
    return SampleTotals(
        steps={
            stage: SentinelStepCounts(
                total=counts.total,
                judged=counts.judged,
                unjudged=dict(counts.unjudged),
            )
            for stage, counts in totals.steps.items()
        },
        # left out is unknown, and not none
        actions=dict(totals.actions) if totals.actions is not None else None,
        human_reviews=(
            SentinelHumanReviewCounts(
                total=reviews.total,
                answered=reviews.answered,
                timed_out=reviews.timed_out,
                cancelled=sum(reviews.cancelled.values()),
            )
            if reviews is not None
            else None
        ),
    )


class _Answered(NamedTuple):
    """What a sidecar answered a copy of an attempt's monitor state with."""

    number: int
    """The copy's number, from 1. Copies can overlap, as when an agent scores twice at once, and settle out of order."""
    totals: SampleTotals | str
    final: bool | None
    """Whether the sidecar said the counts are the attempt's last, or None where it didn't say, as a sidecar that doesn't close attempts doesn't."""


class AttemptTally:
    """Inspect's count of one attempt's calls through a sidecar, and the sidecar's totals at the latest copy of monitor state that answered."""

    def __init__(self) -> None:
        # what the sidecar last said of its records of each request, or None
        # before it answered, or where it didn't say
        self._requests: dict[str, str | None] = {}
        self._copies = 0
        # whether a copy asked the sidecar to close the attempt, as the sample's
        # last does
        self._closing = False
        self.close_asked = False
        """Whether a copy that asks the sidecar to close the attempt was sent. A sidecar that closes attempts then refuses a later request of the attempt, and keeps no record of it. Set as the copy is sent, as the sidecar closes the attempt before its answer arrives."""
        self._answered: _Answered | None = None
        # why the latest copy to begin failed, where it did
        self._failed: str | None = None
        self._withheld = False
        self.held_at: float | None = None
        """When the sidecar first answered a copy of the attempt, and so held its sample, by the event loop's clock."""
        # whether the sidecar said it holds nothing for the sample once it
        # had held it
        self._lost = False

    def sent(self, request_id: str) -> None:
        """Count a send of a request of the attempt through the sidecar."""
        # asked about again after every send, a fetch of a held reply included
        self._requests[request_id] = None

    def answered_about(self, request_id: str, result: dict[str, Any]) -> None:
        """Keep what the sidecar said of its records of a request the attempt sent, as it answers `request_result`."""
        if request_id in self._requests:
            records = result.get("records")
            self._requests[request_id] = records if isinstance(records, str) else None

    def copy_began(self) -> int:
        """Note that a copy of the attempt's monitor state began, which counts as failed until it is settled.

        Returns:
            The copy's number, to settle it with.
        """
        self._copies += 1
        self._failed = "the copy didn't finish"
        self._withheld = False
        return self._copies

    def copy_answered(
        self,
        number: int,
        totals: SampleTotals | str,
        closing: bool = False,
        final: bool | None = None,
    ) -> None:
        """Settle a copy the sidecar answered, with the totals it sent.

        Args:
            number: The copy's number.
            totals: The totals, or why there are none.
            closing: Whether the copy asked the sidecar to close the attempt.
            final: Whether the sidecar said the totals are the attempt's last, or None where it didn't say.
        """
        self._closing = self._closing or closing
        # An answer the sidecar called final stands whatever is copied after
        # it: every later answer about the attempt is the same.
        # One that can't be read gives way to one that can.
        latest = self._answered
        if (
            latest is None
            or (latest.final is not True and (final is True or number > latest.number))
            or (isinstance(latest.totals, str) and final is True)
        ):
            self._answered = _Answered(number, totals, final)
        if number == self._copies:
            self._failed = None

    def copy_failed(
        self, number: int, reason: str, withheld: bool = False, lost: bool = False
    ) -> None:
        """Settle a copy that failed, or that the sidecar refused because it withholds its results.

        Args:
            number: The copy's number.
            reason: Why it failed.
            withheld: Whether the sidecar withholds its results.
            lost: Whether the sidecar said it holds nothing for the sample, in answer to a call sent once it had answered a copy. It then holds the attempt closed no longer.
        """
        if lost:
            self._lost = True
        if number == self._copies:
            self._failed = reason
            self._withheld = withheld

    def stats(
        self,
        sidecar: "Sidecar",
        cancelled: bool,
        resumed: bool = False,
        restarted: bool = False,
    ) -> SentinelStats:
        """The attempt's stats for the sidecar, once the sample won't be retried.

        Inspect can't see a request of the attempt that is still on its way to the sidecar, such as one a proxy holds, so it can't tell by itself whether the counts will still change. So the counts are complete only where the sidecar answered a copy that they are the attempt's last, and it hasn't restarted or lost the sample since, and the attempt didn't resume from a checkpoint. The sidecar says that only of an attempt it closed, once nothing of the attempt is still being judged, and it refuses and doesn't count a request of the attempt that reaches it after the close. A later copy that fails for another reason leaves them complete. Where they aren't complete, they are the final answer's where there is one, or else the latest answer's where there is one, and `incomplete_reason` says why they fall short.

        Args:
            sidecar: The sidecar, as the attempt's latest request reached it.
            cancelled: Whether the sample was cancelled. Its teardown asks the sidecar nothing.
            resumed: Whether the attempt resumed the sample from a checkpoint. The sidecar counts an attempt from its first request, so what it did before the checkpoint isn't in its counts.
            restarted: Whether the sidecar was found to have restarted since the attempt's first request. A restarted sidecar no longer holds an attempt closed.
        """
        remote = SentinelRemoteStats(
            proxy_url=sidecar.proxy_url,
            version=sidecar.version,
            release=sidecar.release,
            model_calls=len(self._requests),
            unrecorded_calls=sum(
                1 for records in self._requests.values() if records in UNRECORDED
            ),
            results_withheld=sidecar.results_withheld,
        )
        answered = self._answered
        if answered is None or isinstance(answered.totals, str):
            return SentinelStats(
                complete=False,
                incomplete_reason=self._unanswered(sidecar, cancelled),
                remote=remote,
            )
        reason: str | None
        if answered.final is not True:
            if self._failed is not None:
                reason = f"the latest copy of the sidecar's counts failed ({self._failed}), so they are an earlier copy's"
            elif not self._closing:
                reason = "the sidecar's counts were copied before the sample's last scoring, so model calls may have gone through it since"
            elif answered.final is None:
                reason = "the sidecar didn't say its counts are final, as a sidecar that doesn't close attempts doesn't, so a model call may have reached it since"
            else:
                reason = "the sidecar was still judging a model call, or waiting for its reply, when its counts were copied"
        elif restarted:
            reason = "the sidecar restarted after its counts were copied, so a model call may have reached it since"
        elif self._lost:
            reason = "the sidecar no longer holds the sample its counts were copied from, so a model call may have reached it since"
        elif resumed:
            reason = "the sample was resumed from a checkpoint, and what the sidecar did before it isn't counted"
        else:
            reason = None
        if reason is not None and cancelled:
            reason += ", and the sample was then cancelled"
        totals = answered.totals
        return SentinelStats(
            steps=totals.steps,
            actions=totals.actions,
            human_reviews=totals.human_reviews,
            complete=reason is None,
            incomplete_reason=reason,
            remote=remote,
        )

    def _unanswered(self, sidecar: "Sidecar", cancelled: bool) -> str:
        # why the attempt has no counts
        if self._answered is not None and isinstance(self._answered.totals, str):
            return self._answered.totals
        if self._withheld or sidecar.results_withheld:
            return "the sidecar withholds its results"
        if self._failed is not None:
            return f"no copy of the sidecar's counts succeeded: {self._failed}"
        if cancelled:
            return "the sample was cancelled before the sidecar's counts were copied"
        return "the sidecar's counts were never copied"


def with_sidecar_stats(
    in_process: dict[str, SentinelStats] | None,
    sidecars: list[tuple["Sidecar", SentinelStats]],
) -> dict[str, SentinelStats] | None:
    """A sample's `sentinel_stats`: the sentinel inside Inspect's, and an entry for each sidecar.

    A sidecar's entry is keyed by the name of the sentinel its probe gave with its proxy's address, or by the address alone where it gave none, as an older sidecar or one that withholds its results doesn't. The address is always in the key, and the sidecar's number where the task found another at that address before it (`Sidecar.number`). So a sidecar has one key in every sample of the task, whatever other sentinels the sample had and whichever it called first, and an eval's totals never add two sentinels together. The numbers are the task's own: in another eval, or a retry, the sidecars at one address may be found in another order.
    """
    merged = dict(in_process or {})
    for sidecar, stats in sidecars:
        name = (
            f"{sidecar.sentinel} ({sidecar.proxy_url})"
            if sidecar.sentinel is not None
            else sidecar.proxy_url
        )
        # one address reached with several sets of credentials
        key = f"{name} ({sidecar.number})" if sidecar.number > 1 else name
        merged[key] = stats
    return merged or None
