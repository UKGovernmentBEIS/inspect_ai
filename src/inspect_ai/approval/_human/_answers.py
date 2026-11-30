"""Hand the answers a person gives the built-in human approver to the approval that records them.

`call_approver` opens a collection while it runs the built-in `human` approver,
and that approver adds each answer it takes from a surface. Around any other
approver the collection is off, so a question a person answers inside it (a
wrapper that calls `human_approver()`, or a sentinel's `human()` judging an
approver's model call) does not reach its event. The event is stamped only from
this collection, never from the `Approval` an approver returns, so an approver
can't mark its own decision as a person's.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterator

from inspect_ai.event._approval import ApprovalHuman

from .._approval import Approval


@dataclass(frozen=True)
class HumanAnswer:
    """An answer a surface returned, with the decision as the person gave it."""

    human: ApprovalHuman
    decision: str
    modified: bool


@dataclass
class _Answers:
    answers: list[HumanAnswer] = field(default_factory=list)


_answers: ContextVar[_Answers | None] = ContextVar("_human_answers", default=None)


@contextmanager
def collect_human_answers(active: bool) -> Iterator[list[HumanAnswer]]:
    """Collect the answers the human approver takes while an approver runs, if `active`; otherwise collect none, from this or any approver inside it."""
    collected = _Answers()
    token = _answers.set(collected if active else None)
    try:
        yield collected.answers
    finally:
        _answers.reset(token)


def note_human_answer(
    surface: str, asked: datetime, answered: datetime, approval: Approval
) -> None:
    """Note an answer a person gave, if an approval is collecting them."""
    collected = _answers.get()
    if collected is not None:
        collected.answers.append(
            HumanAnswer(
                human=ApprovalHuman(surface=surface, asked=asked, answered=answered),
                decision=approval.decision,
                modified=approval.modified is not None,
            )
        )


def human_of(answers: list[HumanAnswer], approval: Approval) -> ApprovalHuman | None:
    """The person's answer the approval carries, if it carries exactly one unchanged."""
    if len(answers) != 1:
        return None
    (answer,) = answers
    if answer.decision != approval.decision or answer.modified != (
        approval.modified is not None
    ):
        return None
    return answer.human
