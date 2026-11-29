"""What a sentinel inside Inspect did over a sample, counted as it judges.

The dispatcher counts each step that reaches the sentinel, how it ended, the
decision it took and the questions its `human()` asked a person. The sample's
teardown reads the counts into `EvalSample.sentinel_stats`.
"""

from weakref import WeakKeyDictionary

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

    def step(self, stage: SentinelStage) -> "StepTally":
        """Count a step that reached the sentinel; the returned tally counts how it ended."""
        counts = self.steps.setdefault(stage, SentinelStepCounts())
        counts.total += 1
        return StepTally(self, counts)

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


# each sample's counts, by its transcript
_tallies: "WeakKeyDictionary[Transcript, SampleTally]" = WeakKeyDictionary()
