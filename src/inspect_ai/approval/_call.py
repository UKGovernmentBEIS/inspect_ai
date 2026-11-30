import inspect
from copy import deepcopy
from logging import getLogger

from inspect_ai._util.logger import warn_once
from inspect_ai._util.registry import registry_log_name
from inspect_ai.event._approval import ApprovalEvent, ApprovalHuman
from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.tool._tool_call import ToolCall, ToolCallView

from ._approval import Approval
from ._approver import Approver
from ._human._answers import collect_human_answers, human_of

logger = getLogger(__name__)


async def call_approver(
    approver: Approver,
    message: str,
    call: ToolCall,
    view: ToolCallView,
    history: list[ChatMessage],
    *,
    execution_id: str | None = None,
    span_id: str | None = None,
) -> Approval:
    # the event records the call as presented, which the approver may change
    presented, presented_view = deepcopy(call), deepcopy(view)

    # run approver (if the approval is still using state then
    # provide that but issue a warning)
    signature = inspect.signature(approver)
    name = registry_log_name(approver)
    # only the built-in human approver's own answers mark its event as a
    # person's (no other approver can register under this name)
    with collect_human_answers(name == "human") as answers:
        if "state" in signature.parameters.keys():
            from inspect_ai.solver._task_state import sample_state

            warn_once(
                logger,
                "Approver 'state' parameter is deprecated (use 'history' instead)",
            )
            approval = await approver(message, call, view, sample_state())  # type: ignore[arg-type]
        else:
            approval = await approver(message, call, view, history)

    # record
    record_approval(
        name,
        message,
        presented,
        presented_view,
        approval,
        execution_id=execution_id,
        span_id=span_id,
        human=human_of(answers, approval),
    )

    # return approval
    return approval


def record_approval(
    approver_name: str,
    message: str,
    call: ToolCall,
    view: ToolCallView | None,
    approval: Approval,
    *,
    execution_id: str | None = None,
    span_id: str | None = None,
    human: ApprovalHuman | None = None,
) -> None:
    """Record an approval decision as an `ApprovalEvent`.

    The event holds copies of the call, view and modified call, since the
    event stores objects by reference and later code can change them. It is
    recorded in `span_id`, else in the current span. `human` is how a person
    gave the decision, which only `call_approver` knows.
    """
    from inspect_ai.log._transcript import transcript

    transcript()._event(
        ApprovalEvent(
            message=message,
            call=deepcopy(call),
            execution_id=execution_id,
            span_id=span_id,
            view=deepcopy(view),
            approver=approver_name,
            decision=approval.decision,
            modified=deepcopy(approval.modified),
            explanation=approval.explanation,
            metadata=approval.metadata,
            human=human,
        )
    )
