from datetime import datetime, timezone
from logging import getLogger

from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.tool._tool_call import ToolCall, ToolCallView
from inspect_ai.util._notify import notify

from .._approval import Approval, ApprovalDecision
from .._approver import Approver
from .._registry import approver
from ._answers import note_human_answer
from .console import console_approval
from .panel import panel_approval

logger = getLogger(__name__)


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

        # deferred: the ACP shim imports `acp.schema`, the single largest
        # cost of `import inspect_ai`, and only matters once a human
        # approval is actually requested
        from .acp import request_human_approval_via_acp

        asked = datetime.now(timezone.utc)

        def answered(surface: str, approval: Approval) -> Approval:
            # the record that a person gave this answer, which the approval's
            # event carries only if it records this same decision
            note_human_answer(surface, asked, datetime.now(timezone.utc), approval)
            return approval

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
            # Phase 14: if ACP clients (Zed via `inspect acp --stdio`,
            # the Phase 15 TUI, etc.) are attached to this sample, route
            # the prompt through ACP `session/request_permission` so the
            # operator can respond in the editor they're working in.
            # Returns None when the sample isn't reachable over ACP (no
            # ACP server accepting clients) or the shim hit an internal
            # error, and we fall through to the in-proc panel / console
            # below. Otherwise it waits until an attached client answers.
            acp_result = await request_human_approval_via_acp(
                message=message, call=call, view=view, choices=choices
            )
            if acp_result is not None:
                return answered("acp", acp_result)

            # try to use the panel approval (available in fullscreen display)
            try:
                return answered(
                    "panel",
                    await panel_approval(message, call, view, history, choices),
                )

            # fallback to plain console approval (available in all displays)
            except NotImplementedError:
                return answered(
                    "console", console_approval(message, view, choices, call)
                )

    return approve
