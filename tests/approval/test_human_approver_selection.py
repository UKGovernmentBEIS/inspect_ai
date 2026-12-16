from unittest.mock import AsyncMock, Mock

import anyio
import pytest

from inspect_ai.approval import Approval, ApprovalDecision, human_approver
from inspect_ai.approval._approval import approval_cancelled, cancelled_approval
from inspect_ai.approval._human import acp, approver
from inspect_ai.approval._human.manager import ApprovalRequest
from inspect_ai.tool import ToolCall, ToolCallView


@pytest.mark.parametrize("surface", ["editor", "panel", "console"])
async def test_unoffered_answer_is_blocked_from_every_surface(
    monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    unexpected = Approval(decision="approve")
    editor = AsyncMock(return_value=unexpected if surface == "editor" else None)
    panel = AsyncMock(return_value=unexpected)
    if surface == "console":
        panel.side_effect = NotImplementedError
    console = Mock(return_value=unexpected)
    monkeypatch.setattr(acp, "request_human_approval_via_acp", editor)
    monkeypatch.setattr(approver, "panel_approval", panel)
    monkeypatch.setattr(approver, "console_approval", console)

    call = ToolCall(id="1", function="example", arguments={})
    answer = await human_approver(["reject", "terminate"])(
        "Choose", call, ToolCallView(), []
    )

    assert answer.decision == "reject"
    assert approval_cancelled(answer)
    assert answer.explanation is not None
    assert "(approve)" in answer.explanation
    assert "reject, terminate" in answer.explanation
    assert editor.await_count == 1
    assert panel.await_count == (surface != "editor")
    assert console.call_count == (surface == "console")


@pytest.mark.parametrize("decision", ["approve", "reject", "escalate", "terminate"])
async def test_offered_selection_retains_its_details(
    monkeypatch: pytest.MonkeyPatch, decision: ApprovalDecision
) -> None:
    selected = Approval(
        decision=decision, explanation="Selected", metadata={"client": "ui"}
    )
    monkeypatch.setattr(
        acp, "request_human_approval_via_acp", AsyncMock(return_value=selected)
    )
    call = ToolCall(id="1", function="example", arguments={})
    answer = await human_approver([decision])("Choose", call, ToolCallView(), [])
    assert answer is selected
    assert not approval_cancelled(answer)


async def test_dismissal_ends_the_request_even_when_reject_was_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dismissal = cancelled_approval("reject", "Editor dismissed the request")
    panel = AsyncMock()
    monkeypatch.setattr(
        acp, "request_human_approval_via_acp", AsyncMock(return_value=dismissal)
    )
    monkeypatch.setattr(approver, "panel_approval", panel)
    call = ToolCall(id="1", function="example", arguments={})
    answer = await human_approver(["approve"])("Choose", call, ToolCallView(), [])
    assert answer == dismissal
    assert approval_cancelled(answer)
    panel.assert_not_awaited()


async def test_task_cancellation_propagates_without_trying_the_next_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def cancelled(**kwargs: object) -> Approval:
        await anyio.sleep_forever()
        pytest.fail("A cancelled request cannot return a selection")

    panel = AsyncMock()
    monkeypatch.setattr(acp, "request_human_approval_via_acp", cancelled)
    monkeypatch.setattr(approver, "panel_approval", panel)
    call = ToolCall(id="1", function="example", arguments={})
    with anyio.CancelScope() as scope:
        scope.cancel()
        await human_approver()("Choose", call, ToolCallView(), [])
    assert scope.cancelled_caught
    panel.assert_not_awaited()


async def test_configured_choices_are_independent_of_mutable_ui_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def read_choice(request: ApprovalRequest) -> Approval:
        assert request.choices == ["terminate"]
        request.choices.append("approve")
        return Approval(decision="approve")

    monkeypatch.setattr(approver, "_read_human_choice", read_choice)
    choices: list[ApprovalDecision] = ["terminate"]
    approve = human_approver(choices)
    choices.append("approve")
    call = ToolCall(id="1", function="example", arguments={})
    for _ in range(2):
        answer = await approve("Choose", call, ToolCallView(), [])
        assert answer.decision == "reject"
        assert approval_cancelled(answer)
