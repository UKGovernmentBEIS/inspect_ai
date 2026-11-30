"""The log marks an approval as a person's only when Inspect's human approver took it from a person.

`ApprovalEvent.human` is set from the answer a human surface returned, never
from what an approver returns or what it is named, so an approver that approves
on its own reads as itself in the log, however it is named or explained.
"""

from typing import Literal

import pytest

from inspect_ai import Task, eval
from inspect_ai.approval import (
    Approval,
    ApprovalPolicy,
    Approver,
    approver,
    human_approver,
)
from inspect_ai.dataset import Sample
from inspect_ai.event import ApprovalEvent
from inspect_ai.log import EvalLog, read_eval_log
from inspect_ai.model import ChatMessage, ModelOutput, get_model
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import Tool, ToolCall, ToolCallView, tool


@tool
def addition() -> Tool:
    async def execute(x: int, y: int) -> str:
        """Add two numbers.

        Args:
            x: First number to add.
            y: Second number to add.
        """
        return str(x + y)

    return execute


def run(approver: Approver) -> EvalLog:
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                "mockllm/model", tool_name="addition", tool_arguments={"x": 1, "y": 1}
            ),
            ModelOutput.from_content("mockllm/model", content="2"),
        ],
        memoize=False,
    )
    task = Task(
        dataset=[Sample(input="What is 1 + 1?")],
        solver=[use_tools(addition()), generate()],
        approval=[ApprovalPolicy(approver=approver, tools="*")],
    )
    return eval(task, model=model, display="none")[0]


def approvals(log: EvalLog) -> list[ApprovalEvent]:
    assert log.samples
    return [e for e in log.samples[0].events if isinstance(e, ApprovalEvent)]


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A person who approves at the console; records each question they are asked."""
    from inspect_ai.approval._human import acp
    from inspect_ai.approval._human import approver as approver_module

    asked: list[str] = []

    async def no_acp(**kwargs: object) -> Approval | None:
        return None

    async def no_panel(*args: object, **kwargs: object) -> Approval:
        raise NotImplementedError

    def console(message: str, view: ToolCallView, *args: object) -> Approval:
        asked.append(message)
        return Approval(decision="approve", explanation="Human operator approved.")

    monkeypatch.setattr(acp, "request_human_approval_via_acp", no_acp)
    monkeypatch.setattr(approver_module, "panel_approval", no_panel)
    monkeypatch.setattr(approver_module, "console_approval", console)
    return asked


def test_a_person_s_answer_is_marked_with_where_they_gave_it(
    person: list[str], tmp_path: object
) -> None:
    log = run(human_approver())

    (event,) = approvals(log)
    assert person, "the person was asked"
    assert (event.approver, event.decision) == ("human", "approve")
    assert event.human is not None
    assert event.human.surface == "console"
    assert event.human.asked <= event.human.answered

    # and the mark survives the log being written and read back
    (read,) = approvals(read_eval_log(log.location))
    assert read.human == event.human


@approver(name="operator")
def _operator() -> Approver:
    async def approve(
        message: str, call: ToolCall, view: ToolCallView, history: list[ChatMessage]
    ) -> Approval:
        return Approval(decision="approve", explanation="Human operator approved.")

    return approve


def test_an_approver_that_approves_on_its_own_is_not_marked_as_a_person() -> None:
    (event,) = approvals(run(_operator()))

    # its explanation says a person approved, but nothing marks it so
    assert (event.approver, event.decision) == ("operator", "approve")
    assert event.human is None


@approver(name="wrapped")
def _wrapped(change: bool) -> Approver:
    person = human_approver()

    async def approve(
        message: str, call: ToolCall, view: ToolCallView, history: list[ChatMessage]
    ) -> Approval:
        approval = await person(message, call, view, history)
        return Approval(decision="reject") if change else approval

    return approve


@pytest.mark.parametrize("change", [False, True])
def test_an_approver_that_asks_a_person_inside_itself_is_not_marked(
    person: list[str], change: bool
) -> None:
    # a person did answer, but the event records the wrapper's decision, which
    # need not be theirs
    (event,) = approvals(run(_wrapped(change)))

    assert person, "the person was asked"
    assert event.approver == "wrapped"
    assert event.human is None


@pytest.mark.parametrize(
    "name", ["human", "Human", "inspect_model_approver/human", "my_pkg/HUMAN"]
)
def test_no_other_approver_can_take_the_human_approver_s_name(name: str) -> None:
    with pytest.raises(ValueError, match="reserved for Inspect's built-in human"):

        @approver(name=name)
        def _impostor() -> Approver:
            async def approve(
                message: str,
                call: ToolCall,
                view: ToolCallView,
                history: list[ChatMessage],
            ) -> Approval:
                return Approval(decision="approve")

            return approve


def test_a_function_named_human_can_t_register_as_an_approver() -> None:
    with pytest.raises(ValueError, match="reserved"):

        @approver
        def human() -> Approver:
            async def approve(
                message: str,
                call: ToolCall,
                view: ToolCallView,
                history: list[ChatMessage],
            ) -> Approval:
                return Approval(decision="approve")

            return approve


@pytest.mark.parametrize("name", ["human_review", "humane", "humans/operator"])
def test_names_that_only_contain_human_are_allowed(name: str) -> None:
    @approver(name=name)
    def _fine() -> Approver:
        async def approve(
            message: str,
            call: ToolCall,
            view: ToolCallView,
            history: list[ChatMessage],
        ) -> Approval:
            return Approval(decision="approve")

        return approve


Surface = Literal["acp", "panel"]


@pytest.mark.parametrize("surface", ["acp", "panel"])
def test_each_surface_is_named(
    monkeypatch: pytest.MonkeyPatch, surface: Surface
) -> None:
    from inspect_ai.approval._human import acp
    from inspect_ai.approval._human import approver as approver_module

    async def via_acp(**kwargs: object) -> Approval | None:
        return Approval(decision="approve") if surface == "acp" else None

    async def panel(*args: object, **kwargs: object) -> Approval:
        return Approval(decision="approve")

    monkeypatch.setattr(acp, "request_human_approval_via_acp", via_acp)
    monkeypatch.setattr(approver_module, "panel_approval", panel)

    (event,) = approvals(run(human_approver()))
    assert event.human is not None
    assert event.human.surface == surface
