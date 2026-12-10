from typing import Any, Literal

from pydantic import BaseModel, Field

from inspect_ai.tool._tool_call import ToolCall

ApprovalDecision = Literal["approve", "modify", "reject", "terminate", "escalate"]
"""Represents the possible decisions in an approval.

Possible values:
  "approve": The action is approved.
  "modify": The action is approved with modification.
  "reject": The action is rejected.
  "terminate": Evaluation of the sample should be terminated.
  "escalate": The decision is escalated to another approver.
"""


class Approval(BaseModel):
    """Approval details (decision, explanation, etc.)"""

    decision: ApprovalDecision
    """Approval decision."""

    modified: ToolCall | None = Field(default=None)
    """Modified tool call for decision 'modify'."""

    explanation: str | None = Field(default=None)
    """Explanation for decision."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional approval metadata."""


APPROVAL_CANCELLED = "cancelled"
"""Metadata key of an approval that stands in for a person who didn't choose."""


def cancelled_approval(decision: ApprovalDecision, explanation: str) -> Approval:
    """The approval a surface answers with when its request was cancelled before a person chose, so that the call fails closed."""
    return Approval(
        decision=decision, explanation=explanation, metadata={APPROVAL_CANCELLED: True}
    )


def approval_cancelled(approval: Approval) -> bool:
    """Whether the approval is a `cancelled_approval`, and not a person's choice."""
    return bool((approval.metadata or {}).get(APPROVAL_CANCELLED))
