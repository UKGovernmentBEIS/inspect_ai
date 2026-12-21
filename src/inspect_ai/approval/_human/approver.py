from logging import getLogger
from typing import Protocol

from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.tool._tool_call import ToolCall, ToolCallView
from inspect_ai.util._notify import notify

from .._approval import (
    Approval,
    ApprovalDecision,
    approval_cancelled,
    cancelled_approval,
)
from .._approver import Approver
from .._registry import approver
from .console import console_approval
from .manager import ApprovalRequest
from .panel import panel_approval

logger = getLogger(__name__)


class HumanApprovalUI(Protocol):
    """Collect an answer to a human approval request."""

    async def __call__(self, request: ApprovalRequest) -> Approval: ...


@approver(name="human")
def human_approver(
    choices: list[ApprovalDecision] = ["approve", "reject", "terminate"],
) -> Approver:
    """Interactive human approver.

    Args:
       choices: Choices to present to human. "modify" is not supported, since a
          human cannot supply a modified tool call; it is dropped with a warning.

    Returns:
       Approver: Interactive human approver.

    Raises:
       ValueError: If there are no choices other than "modify", or a choice
          appears more than once.
    """
    if not choices:
        raise ValueError("The human approver needs at least one choice.")
    for choice in choices:
        if choices.count(choice) > 1:
            raise ValueError(
                f"The human approver got duplicate choice {choice!r}; "
                "list each choice once."
            )
    if "modify" in choices:
        choices = [choice for choice in choices if choice != "modify"]
        if not choices:
            raise ValueError(
                "The human approver does not support the 'modify' choice (a human "
                "cannot supply a modified tool call). Choose at least one of "
                "'approve', 'reject', 'terminate' or 'escalate'."
            )
        logger.warning(
            "The human approver does not support the 'modify' choice (a human "
            "cannot supply a modified tool call), so it will not be offered."
        )

    return _interactive_approver(tuple(choices), _read_human_choice)


def _interactive_approver(
    offered: tuple[ApprovalDecision, ...], read_choice: HumanApprovalUI
) -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        # deferred: `log._samples` sits below this module in the import
        # graph and reaching it at module load closes a cycle (approval ->
        # log -> transcript -> approval)
        from inspect_ai.log._samples import awaiting_human

        # Ping the operator out-of-band via Apprise (no-op when no
        # notification target is configured) regardless of which
        # surface ultimately collects the response.
        await notify(message)

        # Mark the sample as waiting on a person for the whole dispatch —
        # around all three surfaces rather than inside any one of them. The
        # sample is stopped on a human either way, and nothing else says so
        # while it waits: `call_tool` records the tool's own event only once
        # the approval resolves, so an unmarked wait reads as a silently idle
        # sample on the control channel. The function name travels with it as
        # the request's one structural detail.
        with awaiting_human("approval", call.function):
            request = ApprovalRequest(
                message=message,
                call=call,
                view=view,
                history=history,
                choices=list(offered),
            )
            response = await read_choice(request)
            if approval_cancelled(response):
                return response.model_copy(
                    update={"decision": "reject", "modified": None}
                )
            if response.decision in offered:
                return response
            detail = f": {response.explanation}" if response.explanation else ""
            return cancelled_approval(
                "reject",
                f"The approval interface returned an unoffered decision "
                f"({response.decision}{detail}). Offered choices: {', '.join(offered)}.",
            )

    return approve


async def _read_human_choice(request: ApprovalRequest) -> Approval:
    """Try the editor, full-screen panel, then plain console for this request."""
    # Loading the ACP schema is expensive during import and only needed on demand.
    from .acp import request_human_approval_via_acp

    answer = await request_human_approval_via_acp(
        message=request.message,
        call=request.call,
        view=request.view,
        choices=request.choices,
    )
    if answer is not None:
        return answer
    try:
        return await panel_approval(
            request.message,
            request.call,
            request.view,
            request.history,
            request.choices,
        )
    except NotImplementedError:
        return await console_approval(
            request.message, request.view, request.choices, request.call
        )
