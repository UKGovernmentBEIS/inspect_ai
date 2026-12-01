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


class _Request(NamedTuple):
    """What the sidecar last said of a request the attempt sent through it."""

    records: str | None = None
    """Its records of the request, or None before it answered, or where it didn't say."""
    settled: bool = False
    """Whether it has nothing left to judge of the request, as far as Inspect knows: its answer was final, or it never kept the request."""


class CopyBegan(NamedTuple):
    """How things stood for an attempt at a sidecar when a copy of its monitor state began."""

    number: int
    """The copy's number, from 1. Copies can overlap, as when an agent scores twice at once, and settle out of order."""
    sends: int
    """The sends of the attempt's requests through the sidecar so far."""
    settled: bool
    """Whether the sidecar had nothing left to judge of the attempt's requests, as far as Inspect knew."""
    placed: bool
    """Whether the sidecar was known to have taken a request of the attempt, so that what it answers is the attempt's. As the copy began: an answer may have been given before a request that is taken while the copy waits."""


class _Answered(NamedTuple):
    began: CopyBegan
    totals: SampleTotals | str


_FINAL_STATES = frozenset({"decided", "not_judged"})

_PLACED_STATES = frozenset(
    {"decided", "awaiting_reply", "awaiting_review", "awaiting_resend"}
)
"""The states of a request the sidecar read and took as its attempt's. One it is still reading, or couldn't read, may not be."""

_PLACED_REASONS = frozenset({"provider_error", "cancelled", "expired"})
"""Why a request the sidecar took as its attempt's wasn't judged: it was passed on to the provider, or a person was asked about it. The other reasons also cover a request the sidecar never took."""

_REPLY_STAGES = frozenset({"model_output", "tool_call"})
"""The stages of a reply, which only a request the sidecar took has."""


class AttemptTally:
    """Inspect's count of one attempt's calls through a sidecar, and the sidecar's totals at the latest copy of monitor state that answered.

    Args:
        first: Whether the attempt is its sample's first. The sidecar counts by sample, and starts the counts again only when a request of a later attempt reaches it, so until one is known to have, the counts it sends may be an earlier attempt's.
    """

    def __init__(self, first: bool = True) -> None:
        self._requests: dict[str, _Request] = {}
        # every send of the attempt's requests, the provider SDK's retries and
        # resends included
        self._sends = 0
        self._placed = first
        self._copies = 0
        self._answered: _Answered | None = None
        # why the latest copy to begin failed, where it did
        self._failed: str | None = None
        self._withheld = False

    def sent(self, request_id: str) -> None:
        """Count a send of a request of the attempt through the sidecar."""
        self._sends += 1
        # asked about again after every send, a fetch of a held reply included
        self._requests[request_id] = _Request()

    def answered_about(self, request_id: str, result: dict[str, Any]) -> None:
        """Keep what the sidecar said of a request the attempt sent, as it answers `request_result`."""
        if request_id not in self._requests:
            return
        records, state = result.get("records"), result.get("state")
        # what can't be read is no answer: it settles nothing
        records = records if isinstance(records, str) else None
        state = state if isinstance(state, str) else None
        held = records == "held"
        # A request whose records were dropped may still be judged: the sidecar
        # says so once any try's records have expired. So it stands as it did.
        settled = (
            self._requests[request_id].settled
            if records == "dropped"
            else records == "unknown" or (held and state in _FINAL_STATES)
        )
        self._requests[request_id] = _Request(records, settled)
        if held and (
            state in _PLACED_STATES
            or (state == "not_judged" and _was_placed(result.get("reason")))
            or _stages_show_placed(result.get("stages"))
        ):
            self._placed = True

    def copy_began(self) -> CopyBegan:
        """Note that a copy of the attempt's monitor state began, which counts as failed until it is settled."""
        self._copies += 1
        self._failed = "the copy didn't finish"
        self._withheld = False
        return CopyBegan(
            self._copies,
            self._sends,
            all(request.settled for request in self._requests.values()),
            self._placed,
        )

    def copy_answered(self, began: CopyBegan, totals: SampleTotals | str) -> None:
        """Settle a copy the sidecar answered, with the totals it sent."""
        if self._answered is None or began.number > self._answered.began.number:
            self._answered = _Answered(
                began,
                totals
                if began.placed
                else "the sidecar isn't known to have received a call of the sample's last attempt, so its counts may be an earlier attempt's",
            )
        if began.number == self._copies:
            self._failed = None

    def copy_failed(
        self, began: CopyBegan, reason: str, withheld: bool = False
    ) -> None:
        """Settle a copy that failed, or that the sidecar refused because it withholds its results."""
        if began.number == self._copies:
            self._failed = reason
            self._withheld = withheld

    def stats(
        self, sidecar: "Sidecar", cancelled: bool, resumed: bool = False
    ) -> SentinelStats:
        """The attempt's stats for the sidecar, once the sample won't be retried.

        The counts are complete only where the latest copy answered, no call went through the sidecar after it began, and the sidecar had nothing left to judge when it began, as far as Inspect knew. Otherwise they are the latest answer's, where there is one, and `incomplete_reason` says why they fall short.

        Args:
            sidecar: The sidecar, as the attempt's latest request reached it.
            cancelled: Whether the sample was cancelled. Its teardown asks the sidecar nothing.
            resumed: Whether the attempt resumed the sample from a checkpoint. The sidecar counts an attempt from its first request, so what it did before the checkpoint isn't in its counts.
        """
        remote = SentinelRemoteStats(
            proxy_url=sidecar.proxy_url,
            version=sidecar.version,
            release=sidecar.release,
            model_calls=len(self._requests),
            unrecorded_calls=sum(
                1
                for request in self._requests.values()
                if request.records in UNRECORDED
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
        if self._failed is not None:
            reason: str | None = (
                f"the latest copy of the sidecar's counts failed ({self._failed}), so they are an earlier copy's"
            )
        elif not answered.began.settled:
            reason = "the sidecar may still have been judging a model call when its counts were copied"
        elif answered.began.sends != self._sends:
            reason = "model calls went through the sidecar after its counts were copied"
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


def _was_placed(reason: object) -> bool:
    return isinstance(reason, str) and reason in _PLACED_REASONS


def _stages_show_placed(stages: object) -> bool:
    # only a stage that can be read shows anything
    from ._lookup import parse_stages

    return any(
        stage.judged or stage.stage in _REPLY_STAGES
        for stage in parse_stages(stages) or []
    )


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
