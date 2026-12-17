"""What a sentinel inside Inspect did over a sample, counted as it judges.

The dispatcher counts each step that reaches the sentinel, how it ended, the
decision it took and the questions its `human()` asked a person. The sample's
teardown reads the counts into `EvalSample.sentinel_stats`.
"""

from contextvars import ContextVar
from weakref import WeakKeyDictionary, WeakSet

from pydantic import JsonValue

from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai.event._sentinel import SentinelAction, SentinelStage
from inspect_ai.log._sentinel_stats import (
    SentinelHumanReviewCounts,
    SentinelStats,
    SentinelStepCounts,
)
from inspect_ai.log._transcript import Transcript, transcript

from ._context import active_sentinel


class SampleTally:
    """One sample's counts for its sentinel."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.steps: dict[SentinelStage, SentinelStepCounts] = {}
        self.actions: dict[SentinelAction, int] = {}
        self.human_reviews = SentinelHumanReviewCounts()
        self.incomplete_reason: str | None = None
        # steps counted as reaching the sentinel that haven't ended yet
        self.judging = 0

    def step(self, stage: SentinelStage) -> "StepTally":
        """Count a step that reached the sentinel; the returned tally counts how it ended."""
        counts = self.steps.setdefault(stage, SentinelStepCounts())
        counts.total += 1
        self.judging += 1
        return StepTally(self, counts)

    def restore(self, stats: SentinelStats) -> None:
        """Carry on from the counts an earlier attempt of the sample had reached."""
        self.steps = {
            stage: counts.model_copy(deep=True)
            for stage, counts in (stats.steps or {}).items()
        }
        self.actions = dict(stats.actions or {})
        self.human_reviews = (
            stats.human_reviews.model_copy()
            if stats.human_reviews is not None
            else SentinelHumanReviewCounts()
        )
        self.incomplete_reason = (
            None
            if stats.complete
            else stats.incomplete_reason or "incomplete when the sample was resumed"
        )

    def stats(self) -> SentinelStats:
        return SentinelStats(
            steps={
                stage: counts.model_copy(deep=True)
                for stage, counts in self.steps.items()
            },
            actions=dict(self.actions),
            human_reviews=self.human_reviews.model_copy(),
            complete=self.incomplete_reason is None,
            incomplete_reason=self.incomplete_reason,
        )


class StepTally:
    """How one step that reached the sentinel ended, counted once."""

    def __init__(self, sample: SampleTally, counts: SentinelStepCounts) -> None:
        self._sample = sample
        self._counts = counts
        self._ended = False

    def judged(self, action: SentinelAction | None) -> None:
        """The sentinel judged the step, deciding `action` (`None` where no protocol decided)."""
        if self._end():
            self._counts.judged += 1
            if action is not None:
                actions = self._sample.actions
                actions[action] = actions.get(action, 0) + 1

    def unjudged(self, reason: str) -> None:
        """The step's judging didn't finish, for `reason`."""
        if self._end():
            unjudged = self._counts.unjudged
            unjudged[reason] = unjudged.get(reason, 0) + 1

    def cancelled(self) -> None:
        """The step was cancelled before its sentinel decided.

        What the step had done by then, such as a question for a person, is in the counts, but not what it would have done, so the sample's counts are incomplete.
        """
        if self._end():
            unjudged = self._counts.unjudged
            unjudged["cancelled"] = unjudged.get("cancelled", 0) + 1
            if self._sample.incomplete_reason is None:
                self._sample.incomplete_reason = (
                    "cancelled while its sentinel was judging a step"
                )

    def _end(self) -> bool:
        ended, self._ended = self._ended, True
        if not ended:
            self._sample.judging -= 1
        return not ended


def sample_tally() -> SampleTally | None:
    """The current sample's counts, or `None` where no sentinel is active."""
    root = active_sentinel()
    if root is None:
        return None
    current = transcript()
    tally = _tallies.get(current)
    if tally is None:
        tally = _tallies[current] = SampleTally(registry_unqualified_name(root))
    return tally


def sample_sentinel_stats() -> dict[str, SentinelStats] | None:
    """The current sample's `sentinel_stats`, keyed by the name of the sentinel's root; `None` where no sentinel is active."""
    tally = sample_tally()
    return {tally.name: tally.stats()} if tally is not None else None


def dump_sentinel_stats() -> JsonValue:
    """The current sample's `sentinel_stats` so far, for a checkpoint; `None` where no sentinel is active.

    A resumed attempt starts a new transcript, so its counts would start again without them. A step the sentinel is still judging is neither judged nor unjudged yet, and the resumed attempt can't tell whether it ran again, so a checkpoint taken then leaves the counts incomplete.
    """
    tally = sample_tally()
    if tally is None:
        return None
    stats = tally.stats()
    if tally.judging and stats.complete:
        stats.complete = False
        stats.incomplete_reason = (
            "checkpointed while its sentinel was judging a step, then resumed"
        )
    return {tally.name: stats.model_dump(mode="json")}


def restore_sentinel_stats(dumped: JsonValue, *, recorded: bool) -> None:
    """Carry the current sample's counts on from a checkpoint's `dump_sentinel_stats`.

    Args:
        dumped: What the checkpoint recorded.
        recorded: Whether the checkpoint recorded any, which one from before this did not. Without them the steps judged before the checkpoint can't be counted, so the sample's counts are incomplete.
    """
    _resumed.add(transcript())
    tally = sample_tally()
    if tally is None:
        return
    if not recorded:
        tally.incomplete_reason = (
            "resumed from a checkpoint that didn't record its sentinel's counts"
        )
    elif isinstance(dumped, dict) and tally.name in dumped:
        tally.restore(SentinelStats.model_validate(dumped[tally.name]))


def sample_resumed() -> bool:
    """Whether the current attempt resumed its sample from a checkpoint, whether or not a sentinel is active inside Inspect."""
    return transcript() in _resumed


def init_unlogged_sentinel_stats() -> None:
    """Keep the sentinel stats of the task's samples in memory, for a log that holds no samples to add them up from."""
    _unlogged.set({})


def record_unlogged_sentinel_stats(
    id: int | str, epoch: int, stats: dict[str, SentinelStats] | None
) -> None:
    """Keep a sample's sentinel stats, in place of any it had before (a requeued sample), where `init_unlogged_sentinel_stats` asked for them."""
    unlogged = _unlogged.get()
    if unlogged is not None:
        unlogged[(id, epoch)] = stats


def unlogged_sentinel_stats() -> list[dict[str, SentinelStats] | None] | None:
    """The sentinel stats kept for the task's samples; `None` where none were asked for."""
    unlogged = _unlogged.get()
    return list(unlogged.values()) if unlogged is not None else None


# the task's samples' stats, by (id, epoch), where its log holds no samples
_unlogged: ContextVar[
    dict[tuple[int | str, int], dict[str, SentinelStats] | None] | None
] = ContextVar("_unlogged_sentinel_stats", default=None)


# each sample's counts, by its transcript
_tallies: "WeakKeyDictionary[Transcript, SampleTally]" = WeakKeyDictionary()


# the transcripts of attempts that resumed their sample from a checkpoint
_resumed: "WeakSet[Transcript]" = WeakSet()
