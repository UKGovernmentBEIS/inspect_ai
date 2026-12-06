from rich.prompt import Prompt

from inspect_ai._util.transcript import transcript_panel
from inspect_ai.tool._tool_call import ToolCall, ToolCallView
from inspect_ai.util._console import input_screen

from .._approval import Approval, ApprovalDecision
from .util import (
    HUMAN_APPROVED,
    HUMAN_ESCALATED,
    HUMAN_REJECTED,
    HUMAN_TERMINATED,
    render_tool_approval,
)

_EXPLANATIONS: dict[ApprovalDecision, str] = {
    "approve": HUMAN_APPROVED,
    "reject": HUMAN_REJECTED,
    "terminate": HUMAN_TERMINATED,
    "escalate": HUMAN_ESCALATED,
}


def console_approval(
    message: str,
    view: ToolCallView,
    choices: list[ApprovalDecision],
    call: ToolCall,
) -> Approval:
    with input_screen(width=None) as console:
        console.print(
            transcript_panel(
                title="Approve Tool",
                content=render_tool_approval(message, view, call.arguments, call),
            )
        )

        by_key = {choice[0]: choice for choice in choices}
        prompt = " / ".join(
            f"{choice.capitalize()} ({key})" for key, choice in by_key.items()
        )
        key = Prompt.ask(
            prompt, choices=list(by_key), show_choices=False, console=console
        )
        decision = by_key[key]
        console.print(f"Decision: {decision.capitalize()}")
        return Approval(decision=decision, explanation=_EXPLANATIONS[decision])
