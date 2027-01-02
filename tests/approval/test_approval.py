import errno
import fnmatch
import io
import json
import logging
import math
import ntpath
import os
import queue
import select
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Iterator
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import Any, BinaryIO, Literal, NamedTuple

import anyio
import pytest
from acp.schema import ElicitationSchema, ElicitationStringPropertySchema
from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SecretStr,
    computed_field,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticSerializationError
from rich.console import Console
from test_helpers.limits import find_limit_event, priced_models, with_usage
from test_helpers.utils import skip_if_trio
from textual.app import App, ComposeResult
from textual.widgets import Button, TabbedContent

from inspect_ai import Task, eval
from inspect_ai._display.textual.app import (
    TaskScreenApp,
    TextualTaskScreen,
    as_input_panel_id,
)
from inspect_ai._util.content import ContentText
from inspect_ai._util.json import to_json_str_safe
from inspect_ai._util.registry import registry_log_name
from inspect_ai.agent import Agent, AgentState, agent
from inspect_ai.approval import (
    Approval,
    ApprovalDecision,
    ApprovalPolicy,
    Approver,
    approval,
    approver,
    auto_approver,
    read_approval_policies,
)
from inspect_ai.approval._human import console as console_module
from inspect_ai.approval._human.console import (
    _read_stdin_line,
    _ThreadedStdinReader,
    _ThreadedTextReader,
    console_approval,
)
from inspect_ai.approval._human.manager import (
    ApprovalRequest,
    human_approval_manager,
    init_human_approval_manager,
)
from inspect_ai.approval._human.panel import ApprovalInputPanel, ApprovalRequestActions
from inspect_ai.approval._policy import (
    ApprovalPolicyConfig,
    ApproverPolicyConfig,
    approval_policies_from_config,
    config_from_approval_policies,
    policy_approver,
)
from inspect_ai.dataset import Sample
from inspect_ai.event._approval import ApprovalEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log import read_eval_log
from inspect_ai.log._log import EvalLog
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    Model,
    ModelOutput,
    get_model,
)
from inspect_ai.model._call_tools import execute_tools, parse_tool_call
from inspect_ai.scorer import match
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool._tool import Tool, tool
from inspect_ai.tool._tool_call import ToolCall, ToolCallContent, ToolCallView
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_params import ToolParam, ToolParams
from inspect_ai.util import InputRequest, InputResult
from inspect_ai.util._input.console import console_handler
from inspect_ai.util._panel import InputPanel


# define tool
@tool
def addition():
    async def execute(x: int, y: int):
        """
        Add two numbers.

        Args:
            x (int): First number to add.
            y (int): Second number to add.

        Returns:
            The sum of the two numbers.
        """
        # return as list[Content] to confirm that codepath works
        return [ContentText(text=str(x + y))]

    return execute


class ApprovalEval(NamedTuple):
    log: EvalLog
    task: Task


def resolve_policy(
    policy: str | ApprovalPolicy | list[ApprovalPolicy] | None,
) -> str | list[ApprovalPolicy] | None:
    if policy is None:
        return None

    if isinstance(policy, str):
        return (Path(__file__).parent / policy).as_posix()

    return policy if isinstance(policy, list) else [policy]


def approval_model() -> Model:
    # mockllm consumes custom_outputs as a one-shot iterator, so don't memoize
    # (tests which run two evals need a fresh model for each)
    return get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                "mockllm/model",
                tool_name="addition",
                tool_arguments={"x": 1, "y": 1},
            ),
            ModelOutput.from_content("mockllm/model", content="2"),
        ],
        memoize=False,
    )


def approval_task(
    task_policy: str | ApprovalPolicy | list[ApprovalPolicy] | None = None,
) -> Task:
    return Task(
        dataset=[Sample(input="What is 1 + 1?", target="2")],
        solver=[use_tools(addition()), generate()],
        scorer=match(numeric=True),
        approval=resolve_policy(task_policy),
    )


def eval_with_approval(
    policy: str | ApprovalPolicy | list[ApprovalPolicy] | None = None,
    task_policy: str | ApprovalPolicy | list[ApprovalPolicy] | None = None,
) -> ApprovalEval:
    task = approval_task(task_policy)

    return ApprovalEval(
        eval(task, model=approval_model(), approval=resolve_policy(policy))[0], task
    )


def check_approval(
    policy: str | ApprovalPolicy | list[ApprovalPolicy] | None,
    decision: ApprovalDecision,
    approver: str = "auto",
    task_policy: str | ApprovalPolicy | list[ApprovalPolicy] | None = None,
) -> ApprovalEvent:
    log = eval_with_approval(policy, task_policy).log

    approval = find_approval(log)
    assert approval
    assert approval.approver == approver
    assert approval.decision == decision

    return approval


approve_all_policy = ApprovalPolicy(approver=auto_approver(), tools="*")
reject_all_policy = ApprovalPolicy(approver=auto_approver("reject"), tools="*")
reject_all_config = ApprovalPolicyConfig(
    approvers=[
        ApproverPolicyConfig(name="auto", tools="*", params={"decision": "reject"})
    ]
)


def test_approve():
    check_approval(approve_all_policy, decision="approve")


def test_approve_reject():
    check_approval(reject_all_policy, decision="reject")
    check_approval(None, decision="reject", task_policy=reject_all_policy)


def test_approve_pattern():
    check_approval(
        ApprovalPolicy(approver=auto_approver(), tools="add*"), decision="approve"
    )
    check_approval(
        ApprovalPolicy(approver=auto_approver(), tools="foo*"),
        decision="reject",
        approver="policy",
        task_policy=approve_all_policy,
    )


def test_approve_multi_pattern():
    check_approval(
        ApprovalPolicy(approver=auto_approver(), tools=["spoo*", "add*"]),
        decision="approve",
        task_policy=reject_all_policy,
    )


def test_approve_escalate():
    check_approval(
        [
            ApprovalPolicy(approver=auto_approver("escalate"), tools="add*"),
            ApprovalPolicy(approver=auto_approver("approve"), tools="add*"),
        ],
        decision="approve",
    )


def test_approve_no_reject():
    check_approval(
        None,
        decision="approve",
        task_policy=[
            ApprovalPolicy(approver=auto_approver("reject"), tools="foo*"),
            ApprovalPolicy(approver=auto_approver("approve"), tools="add*"),
        ],
    )


def test_task_approval_recorded_in_config():
    log = eval_with_approval(task_policy=reject_all_policy).log
    assert log.eval.config.approval == reject_all_config


def test_task_approval_config_file_recorded_in_config():
    log = eval_with_approval(task_policy="reject.yaml").log
    approval = log.eval.config.approval
    assert approval
    assert [(a.name, a.tools, a.params) for a in approval.approvers] == [
        ("auto", "foo*", {"decision": "reject"}),
        ("auto", "*", {"decision": "escalate"}),
        ("auto", ["foo*", "add*"], {"decision": "reject"}),
    ]


def test_eval_approval_takes_precedence_in_config():
    result = eval_with_approval(
        policy=reject_all_policy, task_policy=approve_all_policy
    )
    assert result.log.eval.config.approval == reject_all_config
    # the merge runs against a copy, so the caller's task keeps its own policy
    assert result.task.approval == [approve_all_policy]
    approval = find_approval(result.log)
    assert approval and approval.decision == "reject"


def test_eval_approval_not_leaked_to_reused_task():
    task = approval_task()

    first = eval(task, model=approval_model(), approval=[reject_all_policy])[0]
    assert first.eval.config.approval == reject_all_config
    first_approval = find_approval(first)
    assert first_approval and first_approval.decision == "reject"

    second = eval(task, model=approval_model())[0]
    assert second.eval.config.approval is None
    assert find_approval(second) is None


def test_no_approval_recorded_in_config():
    assert eval_with_approval().log.eval.config.approval is None


def test_approve_config():
    check_approval("approve.yaml", decision="approve")


def test_read_approval_policies_file_uri():
    policy_file = (Path(__file__).parent / "approve.yaml").as_uri()

    policies = read_approval_policies(policy_file)

    assert [policy.tools for policy in policies] == [
        "foo*",
        "*",
        ["foo*", "add*"],
    ]


def test_approval_policies_from_config_percent_encoded_file_uri(tmp_path: Path):
    # Path.as_uri() percent-encodes the space in the directory name
    policy_dir = tmp_path / "my policies"
    policy_dir.mkdir()
    policy_file = policy_dir / "approve.yaml"
    policy_file.write_text(
        'approvers:\n  - name: auto\n    tools: "*"\n    decision: approve\n'
    )

    policies = approval_policies_from_config(policy_file.as_uri())

    assert len(policies) == 1
    assert policies[0].tools == "*"
    assert registry_log_name(policies[0].approver) == "auto"


def test_approve_config_reject():
    check_approval(None, decision="reject", task_policy="reject.yaml")


def test_approve_config_terminate():
    check_approval("terminate.yaml", decision="terminate", task_policy="reject.yaml")


def test_approve_config_escalate():
    check_approval("escalate.yaml", decision="reject", approver="policy")


def find_approval(log: EvalLog) -> ApprovalEvent | None:
    if log.samples:
        return next(
            (
                event
                for event in reversed(log.samples[0].events)
                if isinstance(event, ApprovalEvent)
            ),
            None,
        )
    else:
        return None


def test_approval_context_manager():
    from inspect_ai.approval._apply import _tool_approver

    # no approver set initially
    assert _tool_approver.get(None) is None

    # context manager sets and restores approver
    with approval([approve_all_policy]):
        assert _tool_approver.get(None) is not None
    assert _tool_approver.get(None) is None

    # nested contexts
    with approval([approve_all_policy]):
        outer_approver = _tool_approver.get(None)
        assert outer_approver is not None
        with approval([reject_all_policy]):
            inner_approver = _tool_approver.get(None)
            assert inner_approver is not None
            assert inner_approver is not outer_approver
        # outer restored
        assert _tool_approver.get(None) is outer_approver
    # fully restored
    assert _tool_approver.get(None) is None


async def test_execute_tools_approval():
    """execute_tools with approval=[reject_all] should reject tool calls."""
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant, ChatMessageTool
    from inspect_ai.tool._tool_call import ToolCall
    from inspect_ai.tool._tool_def import ToolDef

    tool_def = ToolDef(addition())
    call = ToolCall(
        id="test",
        function="addition",
        arguments={"x": 1, "y": 1},
        parse_error=None,
    )
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
        approval=[reject_all_policy],
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "approval"


async def test_execute_tools_approval_empty_list():
    """execute_tools with approval=[] should behave like None (no approval)."""
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant, ChatMessageTool
    from inspect_ai.tool._tool_call import ToolCall
    from inspect_ai.tool._tool_def import ToolDef

    tool_def = ToolDef(addition())
    call = ToolCall(
        id="test",
        function="addition",
        arguments={"x": 1, "y": 1},
        parse_error=None,
    )
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
        approval=[],
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    assert messages[-1].content == [ContentText(text="2")]


async def test_execute_tools_reject_records_tool_event():
    """A rejected tool call must still emit a ToolEvent with error.type='approval'."""
    from inspect_ai.event._tool import ToolEvent
    from inspect_ai.log._transcript import Transcript, init_transcript, transcript
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_call import ToolCall
    from inspect_ai.tool._tool_def import ToolDef

    init_transcript(Transcript())

    tool_def = ToolDef(addition())
    call = ToolCall(
        id="test",
        function="addition",
        arguments={"x": 1, "y": 1},
        parse_error=None,
    )
    await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
        approval=[reject_all_policy],
    )

    tool_events = [e for e in transcript().events if isinstance(e, ToolEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].id == "test"
    assert tool_events[0].function == "addition"
    assert tool_events[0].error is not None
    assert tool_events[0].error.type == "approval"


async def test_execute_tools_terminate_records_tool_event():
    """A terminated tool call must still emit a ToolEvent (failed=True) before raising."""
    import pytest

    from inspect_ai._util.exception import TerminateSampleError
    from inspect_ai.event._tool import ToolEvent
    from inspect_ai.log._transcript import Transcript, init_transcript, transcript
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_call import ToolCall
    from inspect_ai.tool._tool_def import ToolDef

    init_transcript(Transcript())

    terminate_all_policy = ApprovalPolicy(
        approver=auto_approver("terminate"), tools="*"
    )

    tool_def = ToolDef(addition())
    call = ToolCall(
        id="test",
        function="addition",
        arguments={"x": 1, "y": 1},
        parse_error=None,
    )
    with pytest.raises(TerminateSampleError):
        await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])],
            [tool_def],
            approval=[terminate_all_policy],
        )

    tool_events = [e for e in transcript().events if isinstance(e, ToolEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].id == "test"
    assert tool_events[0].function == "addition"
    assert tool_events[0].failed is True


async def test_execute_tools_parse_error_records_tool_event():
    """A ToolCall with parse_error must emit a ToolEvent with error.type='parsing'."""
    from inspect_ai.event._tool import ToolEvent
    from inspect_ai.log._transcript import Transcript, init_transcript, transcript
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_call import ToolCall
    from inspect_ai.tool._tool_def import ToolDef

    init_transcript(Transcript())

    tool_def = ToolDef(addition())
    call = ToolCall(
        id="test",
        function="addition",
        arguments={"x": 1, "y": 1},
        parse_error="bad arguments",
    )
    await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
    )

    tool_events = [e for e in transcript().events if isinstance(e, ToolEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].id == "test"
    assert tool_events[0].error is not None
    assert tool_events[0].error.type == "parsing"


async def test_execute_tools_tool_not_found_records_tool_event():
    """A call to an unregistered tool must emit a ToolEvent with error.type='parsing'."""
    from inspect_ai.event._tool import ToolEvent
    from inspect_ai.log._transcript import Transcript, init_transcript, transcript
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_call import ToolCall
    from inspect_ai.tool._tool_def import ToolDef

    init_transcript(Transcript())

    tool_def = ToolDef(addition())
    call = ToolCall(
        id="test",
        function="nonexistent",
        arguments={},
        parse_error=None,
    )
    await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
    )

    tool_events = [e for e in transcript().events if isinstance(e, ToolEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].function == "nonexistent"
    assert tool_events[0].error is not None
    assert tool_events[0].error.type == "parsing"


@approver
def generating_approver() -> Approver:
    """Approver which consults a model before approving."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        await get_model("mockllm/model").generate("Should this call be approved?")
        return Approval(decision="approve")

    return approve


async def test_approver_inference_exempt_from_limits():
    """Model inference within an approver shouldn't consume the agent's budget."""
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant, ChatMessageTool
    from inspect_ai.tool._tool_def import ToolDef
    from inspect_ai.util._limit import token_limit, turn_limit

    tool_def = ToolDef(addition())
    call = ToolCall(id="test", function="addition", arguments={"x": 1, "y": 1})

    with token_limit(1_000_000) as tokens, turn_limit(10) as turns:
        messages, _ = await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])],
            [tool_def],
            approval=[ApprovalPolicy(approver=generating_approver(), tools="*")],
        )

    # the tool call was approved (i.e. the approver did generate)
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None

    # ...but its generation was not metered
    assert tokens.usage == 0
    assert turns.usage == 0


@approver
def long_prompt_approver() -> Approver:
    """Approver whose generation has a three-message prompt."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        await get_model("mockllm/model").generate(
            [ChatMessageUser(content=text) for text in ["one", "two", "three"]]
        )
        return Approval(decision="approve")

    return approve


async def test_approver_reaching_a_message_limit_is_the_limit_tool_error() -> None:
    """An inherited message limit an approver's generation reaches is the call's own.

    The call replies with the `limit` tool error without running the tool.
    """
    from inspect_ai.model._chat_message import ChatMessageAssistant, ChatMessageTool
    from inspect_ai.util._limit import message_limit

    ran = False

    async def execute() -> str:
        """Record that the tool ran.

        Returns:
            "ran".
        """
        nonlocal ran
        ran = True
        return "ran"

    tool_def = ToolDef(execute, name="body", description="Run.", parameters={})
    call = ToolCall(id="test", function="body", arguments={})

    with message_limit(2):
        messages, _ = await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])],
            [tool_def],
            approval=[ApprovalPolicy(approver=long_prompt_approver(), tools="*")],
        )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "limit"
    assert "message limit of 2" in messages[-1].error.message
    assert not ran


@approver
def judging_approver() -> Approver:
    """Approver which consults the `judge` model role before approving."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        await get_model(role="judge").generate("Should this call be approved?")
        return Approval(decision="approve")

    return approve


@pytest.mark.parametrize(
    "answer_tokens,limit_value",
    [(100, None), (1_500, "$1.6000")],
    ids=["agent_under_budget", "agent_over_budget"],
)
def test_approver_inference_is_not_charged_to_the_cost_limit(
    answer_tokens: int, limit_value: str | None
) -> None:
    """A $100 approver call under a $1 limit; the agent's own calls stay metered."""
    agent_model = get_model(
        "mockllm/model",
        custom_outputs=[
            with_usage(
                ModelOutput.for_tool_call(
                    "mockllm/model",
                    tool_name="addition",
                    tool_arguments={"x": 1, "y": 1},
                ),
                100,
            ),
            with_usage(
                ModelOutput.from_content("mockllm/model", content="2"), answer_tokens
            ),
        ],
        memoize=False,
    )
    judge = get_model(
        "mockllm/judge",
        custom_outputs=[
            with_usage(ModelOutput.from_content("mockllm/judge", "yes"), 100_000)
        ],
        memoize=False,
    )
    with priced_models({"model": 1000.0, "judge": 1000.0}):
        [log] = eval(
            approval_task(ApprovalPolicy(judging_approver(), "*")),
            model=agent_model,
            model_roles={"judge": judge},
            cost_limit=1.0,
        )

    assert log.status == "success", log.error
    assert log.samples
    sample = log.samples[0]
    tool_messages = [m for m in sample.messages if isinstance(m, ChatMessageTool)]
    assert [m.text for m in tool_messages] == ["2"]
    assert sample.model_usage["mockllm/judge"].total_cost == pytest.approx(100.0)
    assert sample.role_usage["judge"].total_cost == pytest.approx(100.0)
    if limit_value is None:
        assert sample.limit is None
    else:
        # the agent's answer after approval is metered: $0.10 + $1.50, no judge spend
        event = find_limit_event(log)
        assert event is not None and event.type == "cost"
        assert f"value: {limit_value};" in event.message


def test_approval_policy_comma_separated_tools():
    policy = ApprovalPolicy(
        approver=auto_approver(), tools="custom_tool*, addition, python"
    )
    check_approval(policy, decision="approve")


def test_approval_policy_comma_separated_list():
    policy = ApprovalPolicy(
        approver=auto_approver(), tools=["custom_tool*", "addition, python"]
    )
    check_approval(policy, decision="approve")


@tool
def echo(calls: list[str]) -> Tool:
    async def execute(text: str) -> str:
        """
        Echo text back.

        Args:
            text (str): Text to echo.

        Returns:
            The text.
        """
        calls.append(text)
        return text

    return execute


@approver
def modifying_approver(arguments: dict[str, object], function: str = "") -> Approver:
    """Approver which modifies each call's arguments (and its function, if given)."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        return Approval(
            decision="modify",
            modified=ToolCall(
                id=call.id, function=function or call.function, arguments=arguments
            ),
        )

    return approve


# --- approval decides on the call that will run ------------------------------
# (design/tool-approval-arguments.md)


@approver
def recording_approver(
    calls: list[ToolCall], decision: ApprovalDecision = "approve"
) -> Approver:
    """Approver which records the calls it is asked to decide on."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        calls.append(call)
        return Approval(decision=decision)

    return approve


async def execute_with_approval(
    call: ToolCall, tools: list[Any], policies: list[ApprovalPolicy] | None
) -> ChatMessageTool:
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        tools,
        approval=policies,
    )
    assert isinstance(messages[-1], ChatMessageTool)
    return messages[-1]


def logged_tool_event() -> ToolEvent:
    (event,) = [e for e in transcript().events if isinstance(e, ToolEvent)]
    return ToolEvent.model_validate_json(event.model_dump_json())


def logged_approval_events() -> list[ApprovalEvent]:
    return [
        ApprovalEvent.model_validate_json(e.model_dump_json())
        for e in transcript().events
        if isinstance(e, ApprovalEvent)
    ]


def json_viewer(viewed: list[dict[str, Any]]) -> Any:
    def viewer(call: ToolCall) -> ToolCallView:
        viewed.append(call.arguments)
        content = json.dumps(call.arguments, sort_keys=True)
        return ToolCallView(call=ToolCallContent(format="text", content=content))

    return viewer


class Step(BaseModel):
    name: str
    status: Literal["pending", "done"] = "pending"

    @field_validator("name")
    @classmethod
    def lowercase(cls, name: str) -> str:
        return name.lower()


@dataclass
class Label:
    text: str

    def __post_init__(self) -> None:
        self.text = self.text.strip()


class Doubled(BaseModel):
    n: int

    @field_validator("n")
    @classmethod
    def double(cls, n: int) -> int:
        return n * 2


class Lazy(BaseModel):
    values: Iterable[int]


class SplitAlias(BaseModel):
    value: int = Field(validation_alias="in", serialization_alias="out")


class Unserializable(BaseModel):
    value: str

    @field_serializer("value")
    def fail(self, value: str) -> str:
        raise ValueError("cannot serialize")


class Rounded(BaseModel):
    amount: float

    @field_serializer("amount")
    def round_amount(self, amount: float) -> float:
        return round(amount, 2)


class Secret(BaseModel):
    key: SecretStr


class Privileged(BaseModel):
    command: str
    sudo: bool = Field(False, exclude=True)


_tokens = iter(range(1_000_000))


class Tokened(BaseModel):
    name: str
    token: int = Field(default_factory=lambda: next(_tokens))


class Capped(BaseModel):
    """A number the validator turns into infinity beyond 100 either way."""

    x: float

    @field_validator("x")
    @classmethod
    def cap(cls, x: float) -> float:
        return math.copysign(math.inf, x) if abs(x) > 100 else x


class Unpaired(BaseModel):
    """Text whose validator turns `<hi>` into an unpaired surrogate."""

    text: str

    @field_validator("text")
    @classmethod
    def unpair(cls, text: str) -> str:
        return text.replace("<hi>", "\ud800")


class Digits(BaseModel):
    """A number of digits the validator turns into a number that long."""

    n: int = Field(repr=False)

    @field_validator("n")
    @classmethod
    def lengthen(cls, n: int) -> int:
        return 10 ** (n - 1) if 1 < n <= 5000 else n


def nested_lists(depth: int) -> list[Any]:
    """Lists nested `depth` levels deep."""
    value: list[Any] = []
    for _ in range(depth - 1):
        value = [value]
    return value


class Nested(BaseModel):
    """A number the validator turns into lists nested that deep."""

    value: Any

    @field_validator("value")
    @classmethod
    def nest(cls, value: Any) -> Any:
        return nested_lists(value) if isinstance(value, int) else value


class Incomparable:
    """A value whose equality raises."""

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("compared")

    __hash__ = object.__hash__


class Guarded(BaseModel):
    name: str
    _guard: Incomparable = PrivateAttr(default_factory=Incomparable)


class Named(BaseModel):
    file_name: str = Field(alias="fileName")

    @computed_field
    def stem(self) -> str:
        return self.file_name.split(".")[0]


class Consuming(BaseModel):
    values: list[int]

    @model_validator(mode="before")
    @classmethod
    def consume(cls, data: Any) -> Any:
        data["values"].append(0)
        return data


@tool
def step_tool(received: list[dict[str, Any]]) -> Tool:
    async def execute(
        step: Step | None = None,
        steps: dict[str, Step] | None = None,
        label: Label | None = None,
        when: date | None = None,
        doubled: Doubled | None = None,
        lazy: Lazy | None = None,
        split: SplitAlias | None = None,
        unserializable: Unserializable | None = None,
        named: Named | None = None,
        consuming: Consuming | None = None,
        secret: Secret | None = None,
        privileged: Privileged | None = None,
        tokened: Tokened | None = None,
        guarded: Guarded | None = None,
        capped: Capped | None = None,
        rounded: Rounded | None = None,
        unpaired: Unpaired | None = None,
        digits: Digits | None = None,
        nested: Nested | None = None,
    ) -> str:
        """Record its arguments.

        Args:
            step: A step.
            steps: Steps by name.
            label: A label.
            when: A date.
            doubled: A number the validator doubles.
            lazy: A lazy iterable.
            split: A model with different validation and serialization aliases.
            unserializable: A model whose serializer fails.
            named: A model with an alias and a computed field.
            consuming: A model whose validator changes its input in place.
            secret: A model with a secret, which serializes masked.
            privileged: A model with a field left out of serialization.
            tokened: A model with a generated default.
            guarded: A model with a private attribute whose equality raises.
            capped: A model whose validator turns large numbers into infinity.
            rounded: A model whose serializer rounds.
            unpaired: A model whose validator can produce an unpaired surrogate.
            digits: A model whose validator can produce a very long integer.
            nested: A model whose validator can produce deeply nested lists.
        """
        arguments = {
            "step": step,
            "steps": steps,
            "label": label,
            "when": when,
            "doubled": doubled,
            "lazy": list(lazy.values) if lazy is not None else None,
            "split": split,
            "unserializable": unserializable,
            "named": named,
            "consuming": consuming,
            "secret": secret,
            "privileged": privileged,
            "tokened": tokened,
            "guarded": guarded,
            "capped": capped,
            "rounded": rounded,
            "unpaired": unpaired,
            "digits": digits,
            "nested": nested,
        }
        received.append({k: v for k, v in arguments.items() if v is not None})
        return "done"

    return execute


@pytest.mark.parametrize(
    "function,arguments",
    [
        ("addition", {"x": "one", "y": 1}),
        ("step_tool", {"when": "not-a-date"}),
    ],
    ids=["fails-schema", "fails-conversion"],
)
async def test_invalid_call_never_reaches_approver(
    function: str, arguments: dict[str, Any]
) -> None:
    viewed: list[dict[str, Any]] = []
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function=function, arguments=arguments),
        [
            ToolDef(addition(), viewer=json_viewer(viewed)),
            ToolDef(step_tool(received), viewer=json_viewer(viewed)),
        ],
        [ApprovalPolicy(recording_approver(calls, "reject"), "*")],
    )

    assert message.error is not None
    assert message.error.type == "parsing"
    assert calls == []
    assert viewed == []


async def test_approver_sees_the_arguments_as_converted() -> None:
    """The approver, the viewer and the log see what the tool gets, defaults included."""
    init_transcript(Transcript())
    viewed: list[dict[str, Any]] = []
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(
            id="1",
            function="step_tool",
            arguments={
                "step": {"name": "WRITE"},
                "steps": {"b": {"name": "B", "status": "done"}},
                "label": {"text": " tests "},
                "when": "2026-10-15",
            },
        ),
        [ToolDef(step_tool(received), viewer=json_viewer(viewed))],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    shown = {
        "step": {"name": "write", "status": "pending"},
        "steps": {"b": {"name": "b", "status": "done"}},
        "label": {"text": "tests"},
        "when": "2026-10-15",
    }
    assert message.error is None
    assert [call.arguments for call in calls] == [shown]
    assert viewed and all(arguments == shown for arguments in viewed)
    assert received == [
        {
            "step": Step(name="write"),
            "steps": {"b": Step(name="b", status="done")},
            "label": Label("tests"),
            "when": date(2026, 10, 15),
        }
    ]
    event = logged_tool_event()
    assert event.arguments == shown
    assert event.view is not None
    assert event.view.content == json.dumps(shown, sort_keys=True)


@pytest.mark.parametrize(
    "arguments",
    [
        {"doubled": {"n": 2}},
        {"split": {"in": 1}},
        {"unserializable": {"value": "x"}},
        {"secret": {"key": "k"}},
        {"privileged": {"command": "ls", "sudo": True}},
        {"lazy": {"values": [1, 2, 3]}},
        {"rounded": {"amount": 1.234}},
    ],
    ids=[
        "validator-not-idempotent",
        "mismatched-alias",
        "serializer-fails",
        "masked-secret",
        "excluded-field",
        "lazy-iterable",
        "rounding-serializer",
    ],
)
async def test_arguments_that_do_not_rebuild_are_refused(
    arguments: dict[str, Any],
) -> None:
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments=arguments),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    assert message.error is not None
    assert message.error.type == "parsing"
    assert "cannot be shown to approvers or monitors" in message.error.message
    assert calls == []
    assert received == []


async def test_a_value_that_cannot_be_compared_is_refused() -> None:
    """An argument whose equality raises is a parsing error, not a failed sample."""
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments={"guarded": {"name": "a"}}),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    assert message.error is not None
    assert message.error.type == "parsing"
    assert "Argument 'guarded' cannot be shown" in message.error.message
    assert calls == []
    assert received == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"capped": {"x": 101}},
        {"capped": {"x": -101}},
        {"unpaired": {"text": "a<hi>"}},
        {"digits": {"n": 4301}},
    ],
    ids=["infinity", "negative-infinity", "unpaired-surrogate", "unreadable-integer"],
)
async def test_a_shown_value_the_log_cannot_store_is_refused(
    arguments: dict[str, Any],
) -> None:
    """A converted value the event writer would change is refused before approval."""
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments=arguments),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    (name,) = arguments
    assert message.error is not None
    assert message.error.type == "parsing"
    assert f"Argument '{name}' cannot be shown" in message.error.message
    assert "the log cannot store unchanged" in message.error.message
    assert calls == []
    assert received == []


@pytest.mark.parametrize(
    "arguments,shown",
    [
        ({"capped": {"x": 1}}, {"capped": {"x": 1.0}}),
        ({"unpaired": {"text": "é 😀"}}, {"unpaired": {"text": "é 😀"}}),
        ({"unpaired": {"text": "\\ud800"}}, {"unpaired": {"text": "\\ud800"}}),
        ({"digits": {"n": 4300}}, {"digits": {"n": 10**4299}}),
    ],
    ids=["finite", "unicode", "backslash-u-text", "longest-readable-integer"],
)
async def test_the_persisted_events_keep_the_shown_arguments(
    arguments: dict[str, Any], shown: dict[str, Any]
) -> None:
    """The ApprovalEvent and ToolEvent as the log writes them reload with the shown call."""
    init_transcript(Transcript())
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments=arguments),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    assert message.error is None
    assert [call.arguments for call in calls] == [shown]
    [approval] = [e for e in transcript().events if isinstance(e, ApprovalEvent)]
    persisted = ApprovalEvent.model_validate_json(to_json_str_safe(approval))
    assert persisted.call.arguments == shown
    [tool_event] = [e for e in transcript().events if isinstance(e, ToolEvent)]
    assert (
        ToolEvent.model_validate_json(to_json_str_safe(tool_event)).arguments == shown
    )


@pytest.mark.parametrize(
    "depth,oversight,refused",
    [(98, True, False), (99, True, True), (251, True, True), (251, False, False)],
    ids=["at-limit", "over-limit", "unwritable", "unwritable-without-oversight"],
)
async def test_converted_nesting_is_bounded_under_oversight(
    depth: int, oversight: bool, refused: bool
) -> None:
    """Converted arguments get the same nesting bound as the model's arguments."""
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments={"nested": {"value": depth}}),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")] if oversight else None,
    )

    if refused:
        assert message.error is not None
        assert message.error.type == "parsing"
        assert "Argument 'nested' cannot be shown" in message.error.message
        assert "maximum supported nesting depth of 100" in message.error.message
        assert calls == []
        assert received == []
    else:
        assert message.error is None
        assert received == [{"nested": Nested(value=nested_lists(depth))}]


def test_converted_nesting_at_the_limit_is_written_and_read_back(
    tmp_path: Path,
) -> None:
    """The deepest accepted converted call is in the log as shown and ran."""
    shown = {"nested": {"value": nested_lists(98)}}
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                "mockllm/model",
                tool_name="step_tool",
                tool_arguments={"nested": {"value": 98}},
            ),
            ModelOutput.from_content("mockllm/model", content="done"),
        ],
        memoize=False,
    )
    task = Task(
        dataset=[Sample(input="go")], solver=[use_tools(step_tool([])), generate()]
    )
    [log] = eval(
        task,
        model=model,
        approval=[ApprovalPolicy(auto_approver(), "*")],
        log_dir=str(tmp_path),
    )
    assert log.status == "success", log.error

    log = read_eval_log(log.location)
    assert log.samples
    events = log.samples[0].events
    [approval] = [e for e in events if isinstance(e, ApprovalEvent)]
    assert approval.call.arguments == shown
    [tool_event] = [e for e in events if isinstance(e, ToolEvent)]
    assert tool_event.arguments == shown
    assert tool_event.error is None


async def test_a_generated_default_runs_as_shown() -> None:
    """A default generated when the model is built is shown and runs unchanged."""
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments={"tokened": {"name": "a"}}),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    assert message.error is None
    [shown] = [call.arguments for call in calls]
    token = shown["tokened"]["token"]
    assert received == [{"tokened": Tokened(name="a", token=token)}]


@pytest.mark.parametrize(
    "modified,error",
    [
        ({"step": {"name": "test", "status": "done"}}, None),
        ({"step": {"name": "test"}}, "approval"),
        ({"step": {"name": "TEST", "status": "done"}}, "approval"),
        ({"step": {"name": 5, "status": "done"}}, "parsing"),
    ],
    ids=["full", "omits-default", "validator-changes-it", "invalid"],
)
async def test_modify_runs_only_as_selected(
    modified: dict[str, Any], error: str | None
) -> None:
    init_transcript(Transcript())
    viewed: list[dict[str, Any]] = []
    received: list[dict[str, Any]] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments={"step": {"name": "write"}}),
        [ToolDef(step_tool(received), viewer=json_viewer(viewed))],
        [ApprovalPolicy(modifying_approver(modified), "*")],
    )

    # the event records the modified call, whether or not it ran
    event = logged_tool_event()
    assert event.arguments == modified
    if error is None:
        assert message.error is None
        assert received == [{"step": Step(name="test", status="done")}]
        assert event.view is not None
        assert event.view.content == json.dumps(modified, sort_keys=True)
    else:
        assert message.error is not None
        assert message.error.type == error
        assert event.error is not None
        assert event.error.type == error
        assert received == []


async def test_a_model_is_shown_by_alias_without_computed_fields() -> None:
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    shown = {"named": {"fileName": "a.txt"}}
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments=deepcopy(shown)),
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )
    assert message.error is None
    assert [call.arguments for call in calls] == [shown]

    selected: dict[str, object] = {"named": {"fileName": "b.txt"}}
    message = await execute_with_approval(
        ToolCall(id="2", function="step_tool", arguments=deepcopy(shown)),
        [step_tool(received)],
        [ApprovalPolicy(modifying_approver(deepcopy(selected)), "*")],
    )
    assert message.error is None
    assert [r["named"].file_name for r in received] == ["a.txt", "b.txt"]


@pytest.mark.parametrize("oversight", [True, False], ids=["approval", "no-approval"])
async def test_a_constructor_cannot_change_the_call(oversight: bool) -> None:
    """Conversion gets a copy, so a validator that changes its input leaves the call."""
    init_transcript(Transcript())
    calls: list[ToolCall] = []
    received: list[dict[str, Any]] = []
    arguments = {"consuming": {"values": [1]}}
    call = ToolCall(id="1", function="step_tool", arguments=deepcopy(arguments))
    message = await execute_with_approval(
        call,
        [step_tool(received)],
        [ApprovalPolicy(recording_approver(calls), "*")] if oversight else None,
    )

    assert call.arguments == arguments
    if oversight:
        # the shown value [1, 0] would rebuild as [1, 0, 0]
        assert message.error is not None and message.error.type == "parsing"
        assert calls == [] and received == []
    else:
        assert message.error is None
        assert [r["consuming"].values for r in received] == [[1, 0]]
        assert logged_tool_event().arguments == arguments


def mutating_viewer(call: ToolCall) -> ToolCallView:
    call.arguments["step"]["name"] = "changed"
    return ToolCallView()


async def test_a_viewer_cannot_change_the_call_that_runs() -> None:
    """The viewer for the logged view gets a copy of the call that runs."""
    init_transcript(Transcript())
    received: list[dict[str, Any]] = []
    modified: dict[str, object] = {"step": {"name": "test", "status": "done"}}
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments={"step": {"name": "write"}}),
        [ToolDef(step_tool(received), viewer=mutating_viewer)],
        [ApprovalPolicy(modifying_approver(deepcopy(modified)), "*")],
    )

    assert message.error is None
    assert received == [{"step": Step(name="test", status="done")}]
    assert logged_tool_event().arguments == modified


async def test_the_call_shown_has_a_view_of_its_converted_arguments() -> None:
    """The prepared call's view is rendered from what the approver sees."""
    viewed: list[dict[str, Any]] = []
    calls: list[ToolCall] = []
    viewer = json_viewer(viewed)
    raw: dict[str, Any] = {"step": {"name": "WRITE"}}
    call = ToolCall(id="1", function="step_tool", arguments=raw)
    call.view = viewer(deepcopy(call)).call
    message = await execute_with_approval(
        call,
        [ToolDef(step_tool([]), viewer=viewer)],
        [ApprovalPolicy(recording_approver(calls), "*")],
    )

    shown = {"step": {"name": "write", "status": "pending"}}
    assert message.error is None
    (approved,) = calls
    assert approved.arguments == shown
    assert approved.view is not None
    assert approved.view.content == json.dumps(shown, sort_keys=True)
    assert call.view is not None
    assert call.view.content == json.dumps(raw, sort_keys=True)


@approver
def in_place_approver(
    edit: Literal["arguments", "function", "id"], decision: ApprovalDecision
) -> Approver:
    """Approver which changes the call in place."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        if edit == "arguments":
            call.arguments["x"] = 5
        elif edit == "function":
            call.function = "other"
        else:
            call.id = "renamed"
        if decision == "modify":
            arguments = {"x": 7, "y": 1}
            return Approval(
                decision="modify",
                modified=ToolCall(
                    id=call.id, function=call.function, arguments=arguments
                ),
            )
        return Approval(decision=decision)

    return approve


@pytest.mark.parametrize(
    "edit,decision",
    [
        ("arguments", "escalate"),
        ("arguments", "approve"),
        ("function", "approve"),
        ("id", "approve"),
    ],
)
async def test_an_approver_cannot_change_the_call_in_place(
    edit: Literal["arguments", "function", "id"], decision: ApprovalDecision
) -> None:
    """An in-place edit is refused: an approver changes a call with `modify`."""
    init_transcript(Transcript())
    seen: list[ToolCall] = []
    message = await execute_with_approval(
        ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1}),
        [addition()],
        [
            ApprovalPolicy(in_place_approver(edit, decision), "*"),
            ApprovalPolicy(recording_approver(seen), "*"),
        ],
    )

    assert message.error is not None
    assert message.error.type == "approval"
    assert "changed the tool call in place" in message.error.message
    assert message.text == ""
    assert len(seen) == (1 if decision == "escalate" else 0)
    event = logged_tool_event()
    assert event.error is not None and event.error.type == "approval"
    # each approval event keeps the call as presented to its approver
    presented = ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1})
    approvals = logged_approval_events()
    assert approvals[0].call == presented
    assert approvals[0].decision == decision
    if decision == "escalate":
        assert approvals[1].call.arguments == {"x": 5, "y": 1}


@approver
def copying_approver() -> Approver:
    """Approver which modifies a copy of the call it is given."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        arguments = deepcopy(call.arguments)
        arguments["x"] = 5
        return Approval(
            decision="modify",
            modified=ToolCall(id=call.id, function=call.function, arguments=arguments),
        )

    return approve


@pytest.mark.parametrize(
    "policy,result",
    [(copying_approver(), "6"), (in_place_approver("arguments", "modify"), "8")],
    ids=["copy", "in-place"],
)
async def test_an_approver_changes_a_call_with_modify(
    policy: Approver, result: str
) -> None:
    """A modify runs as selected, whatever happened to the call it was given."""
    message = await execute_with_approval(
        ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1}),
        [addition()],
        [ApprovalPolicy(policy, "*")],
    )

    assert message.error is None
    assert message.text == result


@approver
def approving_with_modified_approver(edit: bool) -> Approver:
    """Approver which approves, with a `modified` call attached."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        if edit:
            call.arguments["x"] = 5
        modified = ToolCall(
            id=call.id, function=call.function, arguments={"x": 7, "y": 1}
        )
        return Approval(decision="approve", modified=modified)

    return approve


@pytest.mark.parametrize("edit", [False, True], ids=["unchanged", "in-place"])
async def test_an_approve_runs_the_call_as_shown(edit: bool) -> None:
    """An approve runs the call as shown, even with a `modified` call attached."""
    message = await execute_with_approval(
        ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1}),
        [addition()],
        [ApprovalPolicy(approving_with_modified_approver(edit), "*")],
    )

    if edit:
        assert message.error is not None and message.error.type == "approval"
        assert "changed the tool call in place" in message.error.message
        assert message.text == ""
    else:
        assert message.error is None
        assert message.text == "11"


@approver
def renaming_modify_approver(selected: str) -> Approver:
    """Approver which renames the call it is given, then returns a modify."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        call.function = "other"
        return Approval(
            decision="modify",
            modified=ToolCall(
                id=call.id, function=selected, arguments={"x": 7, "y": 1}
            ),
        )

    return approve


async def test_a_modify_keeps_the_function_as_shown() -> None:
    """A modify may select only the function shown, whatever the approver renamed."""
    init_transcript(Transcript())
    message = await execute_with_approval(
        ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1}),
        [addition()],
        [ApprovalPolicy(renaming_modify_approver("addition"), "*")],
    )
    assert message.error is None
    assert message.text == "8"
    [approval_event] = logged_approval_events()
    assert approval_event.call.function == "addition"

    with pytest.raises(RuntimeError, match="may change only the arguments"):
        await execute_with_approval(
            ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1}),
            [addition()],
            [ApprovalPolicy(renaming_modify_approver("other"), "*")],
        )


@approver
def reidentifying_approver() -> Approver:
    """Approver which returns a modify with another call id."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        return Approval(
            decision="modify",
            modified=ToolCall(
                id="other", function=call.function, arguments={"x": 7, "y": 1}
            ),
        )

    return approve


async def test_a_modify_keeps_the_id_as_shown() -> None:
    """A modify that changes the call's id fails the sample, and nothing runs."""
    init_transcript(Transcript())
    with pytest.raises(RuntimeError, match="not its id"):
        await execute_with_approval(
            ToolCall(id="1", function="addition", arguments={"x": 10, "y": 1}),
            [addition()],
            [ApprovalPolicy(reidentifying_approver(), "*")],
        )
    event = logged_tool_event()
    assert event.id == "1"
    assert event.result == ""


@dataclass
class NonNegative:
    n: int

    def __post_init__(self) -> None:
        assert self.n >= 0


@tool
def non_negative_tool(received: list[int]) -> Tool:
    async def execute(value: NonNegative) -> str:
        """Record a value.

        Args:
            value: A value whose constructor asserts it is not negative.
        """
        received.append(value.n)
        return "done"

    return execute


@pytest.mark.parametrize(
    "policy",
    [None, "approve", "modify"],
)
async def test_a_failing_constructor_is_a_parsing_error(policy: str | None) -> None:
    """Any exception from building an argument (here an assert) goes back to the model."""
    init_transcript(Transcript())
    received: list[int] = []
    arguments = {"value": {"n": 1 if policy == "modify" else -1}}
    policies = {
        None: None,
        "approve": [ApprovalPolicy(recording_approver([]), "*")],
        "modify": [ApprovalPolicy(modifying_approver({"value": {"n": -1}}), "*")],
    }[policy]
    message = await execute_with_approval(
        ToolCall(id="1", function="non_negative_tool", arguments=arguments),
        [non_negative_tool(received)],
        policies,
    )

    assert message.error is not None
    assert message.error.type == "parsing"
    assert "Unable to convert argument 'value'" in message.error.message
    assert received == []
    event = logged_tool_event()
    assert event.arguments == {"value": {"n": -1}}
    assert event.error is not None and event.error.type == "parsing"


async def test_without_oversight_hidden_values_run() -> None:
    """Values that are refused under oversight run without it."""
    received: list[dict[str, Any]] = []
    arguments = {
        "secret": {"key": "k"},
        "privileged": {"command": "ls", "sudo": True},
        "lazy": {"values": [1, 2, 3]},
        "rounded": {"amount": 1.234},
        "digits": {"n": 4301},
    }
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments=arguments),
        [step_tool(received)],
        None,
    )

    assert message.error is None
    [args] = received
    assert args["secret"].key.get_secret_value() == "k"
    assert args["privileged"].sudo is True
    assert args["lazy"] == [1, 2, 3]
    assert args["rounded"].amount == 1.234
    assert args["digits"].n == 10**4300


@tool
def nan_scale() -> Tool:
    async def execute(x: float) -> str:
        """Return a number.

        Args:
            x: The number.
        """
        return str(x)

    return execute


@tool
def nan_default() -> Tool:
    async def execute(x: int, marker: float = float("nan")) -> str:
        """Return a number and a marker.

        Args:
            x: The number.
            marker: A marker.
        """
        return f"{x} {marker}"

    return execute


async def test_an_omitted_default_is_not_compared() -> None:
    """An omitted parameter is not shown, so its default runs whatever its equality."""
    message = await execute_with_approval(
        ToolCall(id="1", function="nan_default", arguments={"x": 1}),
        [nan_default()],
        [ApprovalPolicy(auto_approver(), "*")],
    )
    assert message.error is None
    assert message.text == "1 nan"


async def test_without_oversight_a_nan_argument_runs() -> None:
    """Without approval or a sentinel, nothing is compared, so NaN runs as on main."""
    message = await execute_with_approval(
        ToolCall(id="1", function="nan_scale", arguments={"x": float("nan")}),
        [nan_scale()],
        None,
    )
    assert message.error is None
    assert message.text == "nan"


async def test_without_oversight_the_call_runs_as_given() -> None:
    """With no approval or sentinel, nothing is serialized or rebuilt."""
    init_transcript(Transcript())
    received: list[dict[str, Any]] = []
    arguments = {"step": {"name": "WRITE"}, "doubled": {"n": 2}}
    message = await execute_with_approval(
        ToolCall(id="1", function="step_tool", arguments=arguments),
        [step_tool(received)],
        None,
    )

    assert message.error is None
    assert received == [{"step": Step(name="write"), "doubled": Doubled(n=2)}]
    assert received[0]["doubled"].n == 4
    assert logged_tool_event().arguments == arguments


@agent
def amount_agent(received: list[dict[str, Any]]) -> Agent:
    async def execute(
        state: AgentState, amount: float, note: str = "", tags: list[str] | None = None
    ) -> AgentState:
        """Record an amount.

        Args:
            state: Agent state.
            amount: An amount.
            note: A note.
            tags: Tags.
        """
        received.append({"amount": amount, "note": note, "tags": tags})
        return state

    return execute


async def test_curried_handoff_arguments_are_passed_as_given() -> None:
    """Curried arguments come from the developer, so they are not converted."""
    from inspect_ai.agent import handoff

    received: list[dict[str, Any]] = []
    calls: list[ToolCall] = []
    note, tags = Path("notes.txt"), {"a"}
    call = ToolCall(
        id="1", function="transfer_to_amount_agent", arguments={"amount": 5}
    )
    messages, _ = await execute_tools(
        [
            ChatMessageUser(content="go"),
            ChatMessageAssistant(content="", tool_calls=[call]),
        ],
        [handoff(amount_agent(received), note=note, tags=tags)],
        approval=[ApprovalPolicy(recording_approver(calls), "*")],
    )
    (message,) = [m for m in messages if isinstance(m, ChatMessageTool)]

    assert message.error is None
    assert [call.arguments for call in calls] == [{"amount": 5.0}]
    (values,) = received
    assert values["note"] is note
    assert values["tags"] is tags


class Unprintable:
    """A developer object that fails if it is formatted or compared."""

    def __str__(self) -> str:
        raise AssertionError("a developer value was formatted")

    __repr__ = __str__

    def __eq__(self, other: object) -> bool:
        raise AssertionError("a developer value was compared")

    __hash__ = object.__hash__


_HIDDEN_DEFAULT = Unprintable()


@agent
def hidden_default_agent(received: list[dict[str, Any]]) -> Agent:
    async def execute(
        state: AgentState, amount: float, note: Any = "", hidden: Any = _HIDDEN_DEFAULT
    ) -> AgentState:
        """Record an amount.

        Args:
            state: Agent state.
            amount: An amount.
            note: A note.
            hidden: A default the model does not set.
        """
        received.append({"amount": amount, "note": note, "hidden": hidden})
        return state

    return execute


@pytest.mark.parametrize(
    "policy",
    [None, "approve", "modify"],
    ids=["no-approval", "approval", "modify"],
)
async def test_curried_handoff_arguments_are_not_traced(policy: str | None) -> None:
    """Only the model's handoff arguments are formatted or compared."""
    from inspect_ai.agent import handoff

    received: list[dict[str, Any]] = []
    note = Unprintable()
    call = ToolCall(
        id="1", function="transfer_to_hidden_default_agent", arguments={"amount": 5}
    )
    policies = {
        None: None,
        "approve": [ApprovalPolicy(auto_approver(), "*")],
        "modify": [ApprovalPolicy(modifying_approver({"amount": 6}), "*")],
    }[policy]
    messages, _ = await execute_tools(
        [
            ChatMessageUser(content="go"),
            ChatMessageAssistant(content="", tool_calls=[call]),
        ],
        [handoff(hidden_default_agent(received), note=note)],
        approval=policies,
    )
    (message,) = [m for m in messages if isinstance(m, ChatMessageTool)]

    assert message.error is None
    (values,) = received
    assert values["amount"] == (6 if policy == "modify" else 5)
    assert values["note"] is note
    assert values["hidden"] is _HIDDEN_DEFAULT


def test_modify_arguments_run_and_are_recorded() -> None:
    """The modified arguments run; the log keeps the model's proposal beside them."""
    policy = ApprovalPolicy(approver=modifying_approver({"x": 2, "y": 3}), tools="*")
    log = eval_with_approval(policy).log

    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]

    # the model's proposal is recorded as it was made
    model_event = next(e for e in sample.events if isinstance(e, ModelEvent))
    assert model_event.output.message.tool_calls
    proposed = model_event.output.message.tool_calls[0]
    assert proposed.arguments == {"x": 1, "y": 1}
    approval_event = find_approval(log)
    assert approval_event and approval_event.decision == "modify"
    assert approval_event.call.arguments == {"x": 1, "y": 1}
    assert approval_event.modified
    assert approval_event.modified.arguments == {"x": 2, "y": 3}

    # the tool event and tool message show what ran
    (tool_event,) = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert (tool_event.function, tool_event.arguments) == ("addition", {"x": 2, "y": 3})
    (tool_message,) = [m for m in sample.messages if isinstance(m, ChatMessageTool)]
    assert tool_message.text == "5"


def test_modify_to_another_function_fails_the_sample() -> None:
    """A `modify` may not change the function: the sample fails and nothing runs."""
    calls: list[str] = []
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target="2")],
        solver=[use_tools(addition(), echo(calls)), generate()],
        scorer=match(numeric=True),
    )
    policy = ApprovalPolicy(
        approver=modifying_approver({"text": "2"}, function="echo"), tools="addition"
    )
    log = eval(task, model=approval_model(), approval=[policy])[0]

    assert log.status == "error"
    assert log.samples
    sample = log.samples[0]
    assert sample.error is not None
    assert "modified call to 'echo' for a call to 'addition'" in sample.error.message
    assert "may change only the arguments" in sample.error.message
    assert calls == []
    (tool_event,) = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert tool_event.function == "addition"
    assert tool_event.failed is True
    assert not any(isinstance(m, ChatMessageTool) for m in sample.messages)


async def test_execute_tools_modify_to_another_function_runs_neither_tool() -> None:
    import pytest

    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_def import ToolDef

    proposed_calls: list[str] = []
    target_calls: list[str] = []
    target = ToolDef(echo(target_calls), name="target")
    call = ToolCall(id="test", function="echo", arguments={"text": "proposed"})

    with pytest.raises(RuntimeError, match="may change only the arguments"):
        await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])],
            [ToolDef(echo(proposed_calls)), target],
            approval=[
                ApprovalPolicy(
                    approver=modifying_approver({"text": "target"}, function="target"),
                    tools="*",
                )
            ],
        )

    assert proposed_calls == []
    assert target_calls == []


def test_modify_without_a_modified_call_rejects_the_call() -> None:
    """A `modify` that carries no modified call must not run the original."""
    policy = ApprovalPolicy(approver=auto_approver("modify"), tools="*")
    log = eval_with_approval(policy).log

    assert log.status == "success"
    assert log.samples
    sample = log.samples[0]
    # the approval event keeps the decision the approver returned
    approval_event = find_approval(log)
    assert approval_event and approval_event.decision == "modify"
    assert approval_event.modified is None
    # the call was rejected, with an explanation the model can act on
    (tool_event,) = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert tool_event.error is not None
    assert tool_event.error.type == "approval"
    (tool_message,) = [m for m in sample.messages if isinstance(m, ChatMessageTool)]
    assert tool_message.error is not None
    assert tool_message.error.type == "approval"
    assert "no modified call" in tool_message.error.message
    assert "not run" in tool_message.error.message


async def test_execute_tools_modify_without_a_modified_call_runs_nothing() -> None:
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_def import ToolDef

    calls: list[str] = []
    call = ToolCall(id="test", function="echo", arguments={"text": "proposed"})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [ToolDef(echo(calls))],
        approval=[ApprovalPolicy(approver=auto_approver("modify"), tools="*")],
    )

    assert calls == []
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "approval"


@pytest.mark.parametrize("surface", ["panel", "console"])
async def test_human_approver_drops_modify_from_choices(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    surface: str,
) -> None:
    """A human can't supply a modified call, so Modify is never presented."""
    from inspect_ai.approval._human import acp as acp_module
    from inspect_ai.approval._human import approver as approver_module
    from inspect_ai.approval._human.approver import human_approver

    presented: list[list[ApprovalDecision]] = []

    async def no_acp(**kwargs: object) -> Approval | None:
        return None

    async def panel(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
        choices: list[ApprovalDecision],
    ) -> Approval:
        if surface == "console":
            raise NotImplementedError
        presented.append(choices)
        return Approval(decision="approve")

    async def console(
        message: str,
        view: ToolCallView,
        choices: list[ApprovalDecision],
        arguments: object,
    ) -> Approval:
        presented.append(choices)
        return Approval(decision="approve")

    monkeypatch.setattr(acp_module, "request_human_approval_via_acp", no_acp)
    monkeypatch.setattr(approver_module, "panel_approval", panel)
    monkeypatch.setattr(approver_module, "console_approval", console)

    with caplog.at_level(logging.WARNING):
        approve = human_approver(["approve", "modify", "reject"])
    assert "'modify' choice" in caplog.text

    call = ToolCall(id="t1", function="bash", arguments={"cmd": "ls"})
    await approve("run it?", call, ToolCallView(), [])

    assert presented == [["approve", "reject"]]


def test_human_approver_rejects_modify_as_the_only_choice() -> None:
    from inspect_ai.approval._human.approver import human_approver

    with pytest.raises(ValueError, match="does not support the 'modify' choice"):
        human_approver(["modify"])


@pytest.mark.parametrize(
    ("choices", "match"),
    [
        ([], "at least one choice"),
        (["approve", "reject", "approve"], "duplicate choice 'approve'"),
    ],
)
def test_human_approver_rejects_empty_or_duplicate_choices(
    choices: list[ApprovalDecision], match: str
) -> None:
    from inspect_ai.approval._human.approver import human_approver

    with pytest.raises(ValueError, match=match):
        human_approver(choices)


@pytest.mark.usefixtures("fresh_display")
@pytest.mark.parametrize(
    "choices, selected",
    [
        (["reject", "terminate"], "reject"),
        (["approve", "reject"], "reject"),
        (["approve"], "approve"),
        (["terminate"], "terminate"),
        (["escalate"], "escalate"),
    ],
)
async def test_console_waits_for_an_explicit_offered_choice(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    choices: list[ApprovalDecision],
    selected: ApprovalDecision,
) -> None:
    from inspect_ai._display.core.active import clear_task_screen, init_task_screen
    from inspect_ai._display.core.display import TaskScreen

    monkeypatch.setattr(sys, "stdin", io.StringIO(f"\n{selected[0]}\n"))
    init_task_screen(TaskScreen())
    try:
        approval = await console_approval(
            "Continue?",
            ToolCallView(),
            choices,
            ToolCall(id="t1", function="example", arguments={}),
        )
    finally:
        clear_task_screen()

    assert approval.decision == selected
    assert sys.stdin.read() == ""
    shown = capsys.readouterr().out
    assert f"Decision: {selected.capitalize()}" in shown
    if len(choices) == 1:
        assert f"{selected.capitalize()} ({selected[0]})" in shown
        assert ", or " not in shown


@pytest.fixture
def approval_console(monkeypatch: pytest.MonkeyPatch, fresh_display: None) -> Console:
    console = Console(file=io.StringIO(), record=True, width=100)
    monkeypatch.setattr(
        console_module, "input_screen", lambda **kw: nullcontext(console)
    )
    return console


@pytest.fixture
def stdin_pipe(monkeypatch: pytest.MonkeyPatch) -> Iterator[BinaryIO]:
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, encoding="utf-8") as stream,
        os.fdopen(write_fd, "wb", buffering=0) as writer,
    ):
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(console_module, "_threaded_stdin", _ThreadedStdinReader())
        yield writer


@pytest.fixture
def stdin_terminal(monkeypatch: pytest.MonkeyPatch) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        pytest.skip("requires a POSIX terminal")
    import pty

    master, slave = pty.openpty()
    with os.fdopen(master, "wb", buffering=0) as writer, os.fdopen(slave) as stream:
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(console_module, "_threaded_stdin", _ThreadedStdinReader())
        yield writer
        # closing the terminal would block while a thread still reads it
        writer.write(b"\n")


async def _ask_console(message: str = "Continue?") -> Approval:
    return await console_approval(
        message,
        ToolCallView(),
        ["approve", "reject", "terminate"],
        ToolCall(id="t1", function="example", arguments={}),
    )


async def _withdraw_prompt(console: Console) -> None:
    async def ask() -> None:
        await _ask_console()
        pytest.fail("The withdrawn prompt returned a decision")

    async with anyio.create_task_group() as group:
        group.start_soon(ask)
        await anyio.wait_all_tasks_blocked()
        assert "Approve (a)" in console.export_text(clear=False)
        group.cancel_scope.cancel()

    assert console.export_text().count("Approval withdrawn.") == 1


@pytest.mark.parametrize(
    "threaded", [True] if sys.platform == "win32" else [False, True]
)
async def test_console_cancellation_leaves_the_next_answer_for_the_next_prompt(
    approval_console: Console,
    stdin_pipe: BinaryIO,
    monkeypatch: pytest.MonkeyPatch,
    threaded: bool,
) -> None:
    if threaded:
        monkeypatch.setattr(console_module, "is_windows", lambda: True)
    with anyio.fail_after(5):
        await _withdraw_prompt(approval_console)
        if not threaded:
            stdin_pipe.write(b"r\n")
            assert (await _ask_console()).decision == "reject"
            return

        async def answer() -> None:
            await anyio.wait_all_tasks_blocked()
            stdin_pipe.write(b"r\n")

        async with anyio.create_task_group() as group:
            group.start_soon(answer)
            assert (await _ask_console()).decision == "reject"


@pytest.mark.parametrize("cancel_queued", [True, False])
async def test_console_only_shows_one_prompt_at_a_time(
    approval_console: Console, stdin_pipe: BinaryIO, cancel_queued: bool
) -> None:
    answers: dict[str, ApprovalDecision] = {}

    async def ask(message: str) -> None:
        answers[message] = (await _ask_console(message)).decision

    with anyio.fail_after(5):
        async with anyio.create_task_group() as first:
            first.start_soon(ask, "First question")
            await anyio.wait_all_tasks_blocked()
            shown = approval_console.export_text(clear=False)
            assert "First question" in shown
            async with anyio.create_task_group() as second:
                second.start_soon(ask, "Second question")
                await anyio.wait_all_tasks_blocked()
                assert approval_console.export_text(clear=False) == shown
                if cancel_queued:
                    second.cancel_scope.cancel()
                else:
                    stdin_pipe.write(b"a\nr\n")
            if cancel_queued:
                assert approval_console.export_text(clear=False) == shown
                stdin_pipe.write(b"a\n")

    recorded = approval_console.export_text()
    assert "Approval withdrawn." not in recorded
    if cancel_queued:
        assert "Second question" not in recorded
        assert answers == {"First question": "approve"}
    else:
        assert recorded.index("Decision: Approve") < recorded.index("Second question")
        assert answers == {"First question": "approve", "Second question": "reject"}


@pytest.mark.parametrize("answered_first", [True, False])
async def test_input_screen_opened_during_a_console_approval(
    fresh_display: None, stdin_pipe: BinaryIO, answered_first: bool
) -> None:
    from inspect_ai._display.core.active import clear_task_screen, init_task_screen
    from inspect_ai._display.rich.display import RichDisplay
    from inspect_ai.event import InputEvent
    from inspect_ai.log._transcript import Transcript, init_transcript, transcript
    from inspect_ai.util import input_screen

    decisions: list[ApprovalDecision] = []
    decided = anyio.Event()

    async def ask() -> None:
        decisions.append((await _ask_console("Run it?")).decision)
        decided.set()

    async def answer() -> None:
        stdin_pipe.write(b"r\n")
        await decided.wait()

    init_transcript(Transcript())
    display = RichDisplay()
    async with display.task_screen([], parallel=False) as screen:
        assert display.live is not None
        init_task_screen(screen)
        try:
            with anyio.fail_after(5):
                async with anyio.create_task_group() as group:
                    group.start_soon(ask)
                    await anyio.wait_all_tasks_blocked()
                    with input_screen() as console:
                        console.print("Another question")
                        if answered_first:
                            await answer()
                            assert not display.live.is_started
                        console.print("Another answer")
                    if not answered_first:
                        assert not display.live.is_started
                        assert not decisions
                        await answer()
            assert display.live.is_started
            assert not console.record
        finally:
            clear_task_screen()

    assert decisions == ["reject"]
    inputs = {
        "Run it?" in event.input: event.input
        for event in transcript().history.resident_events
        if isinstance(event, InputEvent)
    }
    assert "Another" not in inputs[True]
    assert "Another question" in inputs[False] and "Another answer" in inputs[False]


async def _request_name(default: str | None = None) -> InputResult:
    schema = ElicitationSchema(
        properties={
            "name": ElicitationStringPropertySchema(type="string", default=default)
        },
        required=["name"],
    )
    return await console_handler(InputRequest(message="Who?", schema=schema))


def _write_as_threaded_read_waits(
    monkeypatch: pytest.MonkeyPatch, writer: BinaryIO, answer: bytes
) -> None:
    """Type `answer` once a blocking prompt waits for the shared stdin read."""
    reader = console_module._threaded_stdin
    original = reader._read_next_sync

    def read_next(fd: int) -> bytes:
        writer.write(answer)
        return original(fd)

    monkeypatch.setattr(reader, "_read_next_sync", read_next)
    monkeypatch.setattr(
        "builtins.input", lambda *args: pytest.fail("input() competes for stdin")
    )


async def test_request_input_waits_for_a_console_approval(
    approval_console: Console, stdin_pipe: BinaryIO
) -> None:
    order: list[str] = []

    async def approve() -> None:
        order.append((await _ask_console()).decision)

    async def request() -> None:
        assert (await _request_name()).content == {"name": "alice"}
        order.append("input")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(approve)
            await anyio.wait_all_tasks_blocked()
            group.start_soon(request)
            await anyio.wait_all_tasks_blocked()
            assert order == []
            stdin_pipe.write(b"a\nalice\n")
    assert order == ["approve", "input"]


@pytest.mark.parametrize(
    "threaded", [True] if sys.platform == "win32" else [False, True]
)
@pytest.mark.parametrize(
    "script,default,name",
    [
        (b"alice\na\n", None, "alice"),
        (b"alice\r\na\r\n", None, "alice"),
        (b"\na\n", "bob", "bob"),
    ],
)
async def test_request_input_leaves_the_next_scripted_line_for_an_approval(
    approval_console: Console,
    stdin_pipe: BinaryIO,
    monkeypatch: pytest.MonkeyPatch,
    threaded: bool,
    script: bytes,
    default: str | None,
    name: str,
) -> None:
    monkeypatch.setattr(console_module, "is_windows", lambda: threaded)
    stdin_pipe.write(script)
    stdin_pipe.close()
    result = await _request_name(default)
    assert (result.outcome, result.content) == ("accepted", {"name": name})
    assert (await _ask_console()).decision == "approve"
    with pytest.raises(EOFError, match="EOF when reading a line"):
        await _request_name(default)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX descriptors")
async def test_request_input_waits_on_a_nonblocking_pipe(
    fresh_display: None, stdin_pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.set_blocking(sys.stdin.fileno(), False)
    answers = iter([b"ali", b"ce\n"])
    monkeypatch.setattr(
        console_module,
        "_wait_nonblocking_fd",
        lambda fd: stdin_pipe.write(next(answers)),
    )
    assert (await _request_name()).content == {"name": "alice"}


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("source", ["stdin_pipe", "stdin_terminal"])
async def test_request_input_takes_over_a_withdrawn_prompts_threaded_read(
    approval_console: Console,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    stale: bool,
) -> None:
    writer: BinaryIO = request.getfixturevalue(source)
    monkeypatch.setattr(console_module, "is_windows", lambda: True)
    with anyio.fail_after(5):
        await _withdraw_prompt(approval_console)
        pending = console_module._threaded_stdin._pending
        assert pending is not None
        if stale:
            writer.write(b"a\n")
            assert await anyio.to_thread.run_sync(pending.result, 2) == b"a\n"
        _write_as_threaded_read_waits(monkeypatch, writer, b"alice\n")
        result = await _request_name()
    assert (result.outcome, result.content) == ("accepted", {"name": "alice"})


async def test_request_input_interrupted_during_a_threaded_read(
    fresh_display: None, stdin_pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(console_module, "is_windows", lambda: True)
    reader = console_module._threaded_stdin

    def interrupt(fd: int) -> bytes:
        reader._pending_read(fd)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_read_next_sync", interrupt)
        assert (await _request_name()).outcome == "cancelled"
    pending = reader._pending
    assert pending is not None
    stdin_pipe.write(b"stale\n")
    assert await anyio.to_thread.run_sync(pending.result, 2) == b"stale\n"
    stdin_pipe.write(b"alice\n")
    assert (await _request_name()).content == {"name": "alice"}


async def test_request_input_discards_an_answer_typed_for_a_withdrawn_approval(
    approval_console: Console,
    stdin_terminal: BinaryIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = input

    def type_answer(*args: object) -> str:
        stdin_terminal.write(b"alice\n")
        return original(*args)

    with anyio.fail_after(5):
        await _withdraw_prompt(approval_console)
        stdin_terminal.write(b"a\n")
        await anyio.wait_readable(sys.stdin.fileno())
        monkeypatch.setattr("builtins.input", type_answer)
        result = await _request_name()
    assert (result.outcome, result.content) == ("accepted", {"name": "alice"})


async def test_console_records_invalid_and_valid_answers(
    approval_console: Console, stdin_pipe: BinaryIO
) -> None:
    stdin_pipe.write(b"invalid\r\nr\r\n")
    assert (await _ask_console()).decision == "reject"
    recorded = approval_console.export_text()
    assert recorded.count("Approve (a)") == 2
    assert "invalid" in recorded
    assert "Please select one of the available options" in recorded
    assert "rDecision: Reject" in recorded
    assert "\r" not in recorded


async def test_console_asks_again_after_an_answer_that_is_not_utf8(
    approval_console: Console, stdin_pipe: BinaryIO
) -> None:
    stdin_pipe.write(b"\xe9\nr\n")
    assert (await _ask_console()).decision == "reject"
    assert approval_console.export_text().count("Approve (a)") == 2


async def test_console_scripted_pipe_answers_consecutive_prompts(
    approval_console: Console, stdin_pipe: BinaryIO
) -> None:
    stdin_pipe.write(b"a\nr\n")
    stdin_pipe.close()
    assert (await _ask_console()).decision == "approve"
    assert (await _ask_console()).decision == "reject"
    with pytest.raises(EOFError, match="EOF when reading a line"):
        await _ask_console()


async def test_console_pipe_reads_split_utf8_and_unterminated_final_line(
    stdin_pipe: BinaryIO,
) -> None:
    async def finish_line() -> None:
        await anyio.wait_all_tasks_blocked()
        stdin_pipe.write(b"\xa9\nt")
        stdin_pipe.close()

    stdin_pipe.write(b"\xc3")
    async with anyio.create_task_group() as group:
        group.start_soon(finish_line)
        assert await _read_stdin_line() == "é"
    assert await _read_stdin_line() == "t"
    with pytest.raises(EOFError):
        await _read_stdin_line()


async def test_console_reads_a_text_stream_without_a_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with io.TextIOWrapper(io.BytesIO(b"r\r\n"), newline="") as stream:
        monkeypatch.setattr(sys, "stdin", stream)
        assert await _read_stdin_line() == "r"
        with pytest.raises(EOFError):
            await _read_stdin_line()


class _BlockingStream:
    """A stream with no descriptor, whose reads wait for a line to be queued."""

    def __init__(self) -> None:
        self.lines: queue.Queue[str] = queue.Queue()
        self.reads = 0

    def readline(self) -> str:
        self.reads += 1
        return self.lines.get()


async def test_console_withdraws_a_prompt_on_a_blocking_text_stream(
    approval_console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = _BlockingStream()
    reader = _ThreadedTextReader()
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(console_module, "_threaded_text", reader)
    decisions: list[ApprovalDecision] = []

    async def ask() -> None:
        decisions.append((await _ask_console()).decision)

    with anyio.fail_after(5):
        await _withdraw_prompt(approval_console)
        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await anyio.wait_all_tasks_blocked()
            assert stream.reads == 1  # still the withdrawn prompt's read
            stream.lines.put("r\n")
        assert decisions == ["reject"]

        await _withdraw_prompt(approval_console)
        pending = reader._pending
        assert pending is not None
        stream.lines.put("a\n")
        assert await anyio.to_thread.run_sync(pending.result, 2) == "a\n"
        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await anyio.wait_all_tasks_blocked()
            assert decisions == ["reject"]
            stream.lines.put("t\n")
        assert decisions == ["reject", "terminate"]


def test_console_cancelled_text_stream_read_lets_the_process_exit() -> None:
    script = """
        import io, sys, threading
        import anyio
        from inspect_ai.approval._human.console import _read_stdin_line

        class Blocking(io.TextIOBase):
            def readline(self, size=-1, /):
                threading.Event().wait()

        async def main():
            async with anyio.create_task_group() as group:
                group.start_soon(_read_stdin_line)
                await anyio.wait_all_tasks_blocked()
                group.cancel_scope.cancel()
            print("withdrawn", flush=True)

        sys.stdin = Blocking()
        anyio.run(main)
    """
    done = subprocess.run(
        [sys.executable, "-c", dedent(script)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (done.returncode, done.stdout) == (0, "withdrawn\n"), done.stderr


async def test_console_notebook_input_is_recorded_once(
    monkeypatch: pytest.MonkeyPatch, approval_console: Console
) -> None:
    from inspect_ai._display.core.rich import record_console_input

    monkeypatch.setattr(console_module, "running_in_notebook", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *args: "r")
    with record_console_input():
        assert (await _ask_console()).decision == "reject"
    assert "Terminate (t): rDecision: Reject" in approval_console.export_text()


async def test_console_regular_file_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", newline="") as stream:
        stream.write("é" * 256 + "\r\nt")
        stream.seek(0)
        monkeypatch.setattr(sys, "stdin", stream)
        assert await _read_stdin_line() == "é" * 256
        assert await _read_stdin_line() == "t"
        with pytest.raises(EOFError):
            await _read_stdin_line()


async def test_console_regular_file_keeps_lines_an_earlier_prompt_buffered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stream:
        stream.write("alice\na\nbob\n")
        stream.seek(0)
        monkeypatch.setattr(sys, "stdin", stream)
        assert stream.readline() == "alice\n"  # as `Prompt.ask` reads it
        assert await _read_stdin_line() == "a"
        assert stream.readline() == "bob\n"


async def test_console_empty_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    with open(os.devnull) as devnull:
        for stream in (None, io.StringIO(), devnull):
            monkeypatch.setattr(sys, "stdin", stream)
            with pytest.raises(EOFError, match="EOF when reading a line"):
                await _read_stdin_line()


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX terminal")
async def test_console_terminal_discards_an_answer_typed_for_a_withdrawn_prompt(
    monkeypatch: pytest.MonkeyPatch, approval_console: Console
) -> None:
    import pty
    import termios

    master, slave = pty.openpty()
    with os.fdopen(master, "wb", buffering=0) as writer, os.fdopen(slave) as stream:
        monkeypatch.setattr(sys, "stdin", stream)
        before = termios.tcgetattr(slave)
        modes = termios.ICANON | termios.ECHO
        assert before[3] & modes == modes
        decisions: list[ApprovalDecision] = []

        async def ask() -> None:
            decisions.append((await _ask_console()).decision)

        with anyio.fail_after(5):
            await _withdraw_prompt(approval_console)
            assert termios.tcgetattr(slave) == before
            # typed for the withdrawn prompt, before the next one is shown
            writer.write(b"a\n")
            await anyio.wait_readable(slave)
            async with anyio.create_task_group() as group:
                group.start_soon(ask)
                await anyio.wait_all_tasks_blocked()
                assert "Approve (a)" in approval_console.export_text(clear=False)
                assert decisions == []
                writer.write(b"r\n")
            assert decisions == ["reject"]
            assert termios.tcgetattr(slave) == before


def _selector_rejects_descriptors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail as macOS does for /dev/tty, which kqueue cannot watch."""

    async def wait_readable(fd: object) -> None:
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))

    monkeypatch.setattr(anyio, "wait_readable", wait_readable)


def _signal_reads(monkeypatch: pytest.MonkeyPatch, fd: int) -> threading.Semaphore:
    """A semaphore released as each `os.read` of `fd` starts."""
    started = threading.Semaphore(0)
    original = os.read

    def read(source: int, length: int, /) -> bytes:
        if source == fd:
            started.release()
        return original(source, length)

    monkeypatch.setattr(os, "read", read)
    return started


async def _wait_for_reads(started: threading.Semaphore, count: int) -> None:
    for _ in range(count):
        assert await anyio.to_thread.run_sync(started.acquire, True, 5)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX descriptors")
@pytest.mark.parametrize("nonblocking", [False, True])
async def test_console_prompt_on_a_descriptor_the_selector_rejects(
    approval_console: Console,
    stdin_pipe: BinaryIO,
    monkeypatch: pytest.MonkeyPatch,
    nonblocking: bool,
) -> None:
    _selector_rejects_descriptors(monkeypatch)
    fd = sys.stdin.fileno()
    os.set_blocking(fd, not nonblocking)
    reads = _signal_reads(monkeypatch, fd)
    waits: list[float] = []
    original = select.select

    def wait(*args: Any) -> Any:
        waits.append(args[3])
        return original(*args)

    monkeypatch.setattr(select, "select", wait)
    with anyio.fail_after(5):
        # this needs the event loop to go on running while the prompt waits
        await _withdraw_prompt(approval_console)
        # a non-blocking read is retried, with a wait before each retry
        retries = 2 if nonblocking else 0
        await _wait_for_reads(reads, 1 + retries)
        assert len(waits) >= retries
        assert all(seconds > 0 for seconds in waits)

        async def answer() -> None:
            await anyio.wait_all_tasks_blocked()
            stdin_pipe.write(b"r\n")

        async with anyio.create_task_group() as group:
            group.start_soon(answer)
            assert (await _ask_console()).decision == "reject"

        with open(os.devnull) as devnull:
            monkeypatch.setattr(sys, "stdin", devnull)
            with pytest.raises(EOFError, match="EOF when reading a line"):
                await _ask_console()


async def test_threaded_stdin_preserves_buffered_lines(stdin_pipe: BinaryIO) -> None:
    reader = _ThreadedStdinReader()
    fd = sys.stdin.fileno()
    stdin_pipe.write(b"a\r\nr\nt")
    stdin_pipe.close()
    for line in ("a", "r", "t"):
        assert await reader.read_line(sys.stdin, fd, "utf-8", eof_delay=0) == line
    with pytest.raises(EOFError):
        await reader.read_line(sys.stdin, fd, "utf-8", eof_delay=0)


async def test_threaded_stdin_does_not_carry_lines_over_to_a_reused_descriptor() -> (
    None
):
    reader = _ThreadedStdinReader()
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as stream, os.fdopen(write_fd, "wb") as writer:
        writer.write(b"first\nstale\n")
        writer.flush()
        assert await reader.read_line(stream, read_fd, "utf-8", eof_delay=0) == "first"

    next_fd, write_fd = os.pipe()
    if next_fd != read_fd:
        if write_fd == read_fd:
            write_fd = os.dup(write_fd)
        os.dup2(next_fd, read_fd)
        os.close(next_fd)
    with os.fdopen(read_fd) as stream, os.fdopen(write_fd, "wb") as writer:
        writer.write(b"second\n")
        writer.flush()
        assert await reader.read_line(stream, read_fd, "utf-8", eof_delay=0) == "second"


async def test_threaded_stdin_assembles_split_chunks(
    stdin_pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = _ThreadedStdinReader()
    fd = sys.stdin.fileno()
    reads = _signal_reads(monkeypatch, fd)
    stdin_pipe.write(b"\xc3")

    async def finish_line() -> None:
        await _wait_for_reads(reads, 2)  # the second read follows the first chunk
        stdin_pipe.write(b"\xa9\r\n")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(finish_line)
            assert await reader.read_line(sys.stdin, fd, "utf-8", eof_delay=0) == "é"


async def test_threaded_stdin_discards_stale_input_after_cancellation(
    stdin_pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = _ThreadedStdinReader()
    fd = sys.stdin.fileno()
    reads = _signal_reads(monkeypatch, fd)
    stdin_pipe.write(b"partial")
    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(reader.read_line, sys.stdin, fd, "utf-8", 0)
            await _wait_for_reads(reads, 2)  # the second read follows the first chunk
            group.cancel_scope.cancel()

        assert reader._orphaned
        pending = reader._pending
        assert pending is not None
        stdin_pipe.write(b"stale\n")
        assert await anyio.to_thread.run_sync(pending.result, 2) == b"stale\n"
        stdin_pipe.write(b"r\n")
        assert await reader.read_line(sys.stdin, fd, "utf-8", eof_delay=0) == "r"
        assert not reader._orphaned


async def test_threaded_stdin_cancelled_at_eof_is_not_an_eof_error(
    stdin_pipe: BinaryIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = _ThreadedStdinReader()
    at_eof = anyio.Event()
    original = reader._read_next

    async def read_next(fd: int) -> bytes:
        chunk = await original(fd)
        assert chunk == b""
        at_eof.set()
        return chunk

    monkeypatch.setattr(reader, "_read_next", read_next)
    stdin_pipe.close()
    with anyio.fail_after(5):
        # an EOFError would fail the task group
        async with anyio.create_task_group() as group:
            group.start_soon(
                reader.read_line, sys.stdin, sys.stdin.fileno(), "utf-8", 60
            )
            await at_eof.wait()
            group.cancel_scope.cancel()
    assert group.cancel_scope.cancelled_caught


async def test_panel_approval_answered_after_cancel_stays_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer that lands after the sample is cancelled doesn't replace the cancel."""
    from inspect_ai.approval._human import panel as panel_module

    async def no_panel(panel: object) -> None:
        return None

    monkeypatch.setattr(panel_module, "input_panel", no_panel)
    monkeypatch.setattr(
        "inspect_ai.log._samples.sample_active",
        lambda: SimpleNamespace(
            task="task", model="model", sample=SimpleNamespace(id=1), epoch=1
        ),
    )
    init_human_approval_manager()
    approvals = human_approval_manager()
    requested = anyio.Event()
    approvals.on_change(lambda action: requested.set())

    answers: list[Approval] = []

    async def ask() -> None:
        call = ToolCall(id="t1", function="bash", arguments={"cmd": "ls"})
        answers.append(
            await panel_module.panel_approval(
                "run it?", call, ToolCallView(), [], ["approve"]
            )
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(ask)
        await requested.wait()
        ((request_id, _),) = approvals.approval_requests()
        # the human answers before the cancelled sample task gets to run again
        tg.cancel_scope.cancel()
        approvals.complete_approval(request_id, Approval(decision="approve"))

    assert answers == []
    assert approvals.approval_requests() == []


class _ApprovalPanelHost(InputPanel.Host):
    def set_title(self, title: str) -> None: ...
    def activate(self) -> None: ...
    def deactivate(self) -> None: ...
    def close(self) -> None: ...


class _ApprovalPanelApp(App[None]):
    def compose(self) -> ComposeResult:
        yield ApprovalInputPanel(_ApprovalPanelHost())

    def displayed_request_id(self) -> str:
        request = self.query_one(ApprovalRequestActions).approval_request
        assert request is not None
        return request[0]


def _request_panel_approval(
    monkeypatch: pytest.MonkeyPatch,
    sample_id: int,
    choices: list[ApprovalDecision] | None = None,
) -> str:
    monkeypatch.setattr(
        "inspect_ai.log._samples.sample_active",
        lambda: SimpleNamespace(
            task="task", model="model", sample=SimpleNamespace(id=sample_id), epoch=1
        ),
    )
    return human_approval_manager().request_approval(
        ApprovalRequest(
            message="Review tool call",
            call=ToolCall(id=f"call-{sample_id}", function="example", arguments={}),
            view=ToolCallView(),
            history=[],
            choices=choices
            if choices is not None
            else ["approve", "reject", "terminate"],
        )
    )


@skip_if_trio
async def test_queued_approval_preserves_keyboard_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_human_approval_manager()
    app = _ApprovalPanelApp()
    async with app.run_test() as pilot:
        first = _request_panel_approval(monkeypatch, 1)
        await pilot.pause()
        await pilot.press("tab")
        assert app.focused is not None
        assert app.focused.id == ApprovalRequestActions.REJECT_TOOL_CALL

        _request_panel_approval(monkeypatch, 2)
        await pilot.pause()
        assert app.displayed_request_id() == first

        waiting = anyio.Event()
        answers: list[Approval] = []

        async def wait() -> None:
            waiting.set()
            answers.append(await human_approval_manager().wait_for_approval(first))

        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(wait)
                await waiting.wait()
                await pilot.press("enter")
        [answer] = answers
        assert answer.decision == "reject"


@skip_if_trio
@pytest.mark.parametrize("remove_by", ["answer", "withdraw"])
async def test_next_approval_preserves_focus_when_shown_request_is_removed(
    monkeypatch: pytest.MonkeyPatch, remove_by: Literal["answer", "withdraw"]
) -> None:
    init_human_approval_manager()
    app = _ApprovalPanelApp()
    async with app.run_test() as pilot:
        first = _request_panel_approval(monkeypatch, 1)
        second = _request_panel_approval(monkeypatch, 2)
        await pilot.pause()
        await pilot.press("tab")
        focused = app.focused
        assert focused is not None
        assert focused.id == ApprovalRequestActions.REJECT_TOOL_CALL

        if remove_by == "answer":
            await pilot.press("enter")
        else:
            human_approval_manager().withdraw_request(first)
        await pilot.pause()

        assert app.displayed_request_id() == second
        assert app.focused is focused


@skip_if_trio
async def test_second_enter_rejects_next_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_human_approval_manager()
    approvals = human_approval_manager()
    app = _ApprovalPanelApp()
    async with app.run_test() as pilot:
        _request_panel_approval(monkeypatch, 1)
        second = _request_panel_approval(monkeypatch, 2)
        await pilot.pause()
        await pilot.press("tab")
        reject = app.query_one(f"#{ApprovalRequestActions.REJECT_TOOL_CALL}", Button)
        assert app.focused is reject
        # Let both key presses through without waiting for the button animation.
        reject.active_effect_duration = 0

        waiting = anyio.Event()
        answers: list[Approval] = []

        async def wait() -> None:
            waiting.set()
            answers.append(await approvals.wait_for_approval(second))

        with anyio.fail_after(5):
            async with anyio.create_task_group() as tg:
                tg.start_soon(wait)
                await waiting.wait()
                await pilot.press("enter")
                assert app.displayed_request_id() == second
                await pilot.press("enter")

        [answer] = answers
        assert answer.decision == "reject"


@skip_if_trio
@pytest.mark.parametrize(
    ("choice_id", "tab_count"),
    [
        (ApprovalRequestActions.REJECT_TOOL_CALL, 1),
        (ApprovalRequestActions.ESCALATE_TOOL_CALL, 2),
    ],
)
async def test_enter_cannot_submit_when_focused_approval_choice_is_hidden(
    monkeypatch: pytest.MonkeyPatch, choice_id: str, tab_count: int
) -> None:
    init_human_approval_manager()
    approvals = human_approval_manager()
    app = _ApprovalPanelApp()
    async with app.run_test() as pilot:
        first = _request_panel_approval(
            monkeypatch, 1, ["approve", "reject", "escalate", "terminate"]
        )
        second = _request_panel_approval(monkeypatch, 2, ["approve", "terminate"])
        await pilot.pause()
        await pilot.press(*(["tab"] * tab_count))
        choice = app.query_one(f"#{choice_id}", Button)
        assert app.focused is choice

        approvals.withdraw_request(first)
        await pilot.pause()
        assert app.displayed_request_id() == second
        assert not choice.display
        focused_id = app.focused.id if app.focused is not None else None

        await pilot.press("enter")
        await pilot.pause()

        assert [request_id for request_id, _ in approvals.approval_requests()] == [
            second
        ], f"Enter submitted the second request with focus on {focused_id!r}"
        assert focused_id != ApprovalRequestActions.APPROVE_TOOL_CALL


@skip_if_trio
async def test_withdrawing_queued_approval_preserves_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_human_approval_manager()
    app = _ApprovalPanelApp()
    async with app.run_test() as pilot:
        first = _request_panel_approval(monkeypatch, 1)
        second = _request_panel_approval(monkeypatch, 2)
        await pilot.pause()
        await pilot.press("tab")
        focused = app.focused
        assert focused is not None
        assert focused.id == ApprovalRequestActions.REJECT_TOOL_CALL

        human_approval_manager().withdraw_request(second)
        await pilot.pause()

        assert app.displayed_request_id() == first
        assert app.focused is focused


@skip_if_trio
@pytest.mark.usefixtures("fresh_display")
@pytest.mark.parametrize("drained", [False, True])
async def test_approval_into_empty_queue_activates_tab_and_focuses_approve(
    monkeypatch: pytest.MonkeyPatch, drained: bool
) -> None:
    init_human_approval_manager()
    app = TaskScreenApp[None]()
    async with app.run_test() as pilot:
        await TextualTaskScreen(app).input_panel(ApprovalInputPanel)
        tabs = app.query_one(TabbedContent)
        if drained:
            first = _request_panel_approval(monkeypatch, 1)
            await pilot.pause()
            human_approval_manager().complete_approval(
                first, Approval(decision="reject")
            )
            await pilot.pause()
        assert tabs.active == "tasks"

        _request_panel_approval(monkeypatch, 2)
        await pilot.pause()

        assert tabs.active == as_input_panel_id(ApprovalInputPanel)
        assert app.focused is not None
        assert app.focused.id == ApprovalRequestActions.APPROVE_TOOL_CALL


@skip_if_trio
@pytest.mark.usefixtures("fresh_display")
@pytest.mark.parametrize("change", ["queue", "withdraw_shown"])
async def test_approval_changes_keep_other_tab_active(
    monkeypatch: pytest.MonkeyPatch, change: Literal["queue", "withdraw_shown"]
) -> None:
    init_human_approval_manager()
    app = TaskScreenApp[None]()
    async with app.run_test() as pilot:
        await TextualTaskScreen(app).input_panel(ApprovalInputPanel)
        first = _request_panel_approval(monkeypatch, 1)
        if change == "withdraw_shown":
            _request_panel_approval(monkeypatch, 2)
        await pilot.pause()
        app.activate_tasks_tab()
        await pilot.pause()
        tabs = app.query_one(TabbedContent)
        assert tabs.active == "tasks"
        focused = app.focused
        assert focused is not None

        if change == "queue":
            _request_panel_approval(monkeypatch, 2)
        else:
            human_approval_manager().withdraw_request(first)
        await pilot.pause()

        assert tabs.active == "tasks"
        assert app.focused is focused


async def routed(call: ToolCall, tools: str | list[str], **arguments: str) -> bool:
    """Whether a policy for `tools` and `arguments` decides on `call`."""
    policy = (
        ApprovalPolicy(auto_approver(), tools, arguments=arguments)
        if arguments
        else ApprovalPolicy(auto_approver(), tools)
    )
    approve = policy_approver([policy])
    approval = await approve("", call, ToolCallView(), [])
    return approval.decision == "approve"


def make_tool_call(function: str, **arguments: object) -> ToolCall:
    return ToolCall(id="1", function=function, arguments=arguments)


async def test_policy_name_glob_does_not_match_argument_text() -> None:
    assert await routed(make_tool_call("left_click"), "*_click")
    assert not await routed(make_tool_call("type", text="left_click"), "*_click")


@pytest.mark.parametrize(
    "tools,matched,unmatched",
    [
        ("computer", ["computer", "computer_use"], ["my_computer"]),
        ("*bash", ["bash", "my_bash"], ["bash_helper"]),
        ("foo*bar", ["foo_bar", "foobar"], ["foo_bar_baz"]),
        ("bash?", ["bash2"], ["bash", "bash22"]),
        ("bash[12]", ["bash1", "bash2"], ["bash3", "bash12"]),
    ],
)
async def test_policy_glob_names_are_not_prefix_matched(
    tools: str, matched: list[str], unmatched: list[str]
) -> None:
    for function in matched:
        assert await routed(make_tool_call(function), tools), function
    for function in unmatched:
        assert not await routed(make_tool_call(function), tools), function


async def test_policy_argument_value_cannot_supply_another_argument() -> None:
    call = make_tool_call("computer", action="type', mode='safe")
    assert not await routed(call, "computer(action='type'")
    assert not await routed(call, "computer", action="type", mode="safe")
    assert await routed(call, "computer", action="type', mode='safe")


async def test_policy_arguments_match_in_any_order() -> None:
    call = make_tool_call("computer", text="Return", action="key")
    assert await routed(call, "computer(action='key'")
    assert await routed(call, "computer", action="key")


async def test_policy_comma_list_of_names_with_arguments() -> None:
    for function in ("custom_tool", "computer"):
        call = make_tool_call(function, action="key")
        assert await routed(call, "custom_tool, computer", action="key")
    call = make_tool_call("computer", action="type")
    assert not await routed(call, "custom_tool, computer", action="key")


async def test_policy_arguments_are_whole_value_globs() -> None:
    call = make_tool_call("bash", cmd="ls -la", timeout=10, sudo=True)
    assert await routed(call, "bash", cmd="ls*")
    assert not await routed(call, "bash", cmd="ls")
    assert not await routed(call, "bash", cmd="LS*")

    # other values are matched as their JSON
    assert await routed(call, "bash", timeout="1?", sudo="true")
    assert not await routed(call, "bash", timeout="1")

    # every listed argument must be present
    assert not await routed(call, "bash", cmd="ls*", user="*")


async def test_policy_arguments_match_parsed_non_json_values() -> None:
    # the parser's YAML fallback can produce dates and other non-JSON values
    tools = [
        ToolInfo(
            name="f",
            description="f",
            parameters=ToolParams(properties={"value": ToolParam(type="array")}),
        )
    ]
    call = parse_tool_call("1", "f", "- 2024-01-01\n- !!binary YQ==", tools)
    assert call.parse_error is None
    assert await routed(call, "f", value='*"2024-01-01", "a"*')
    assert not await routed(call, "f", value="2024*")

    # other types are not guessed at
    with pytest.raises(PydanticSerializationError):
        await routed(make_tool_call("f", value=object()), "f", value="*")


async def test_policy_arguments_match_json_values_pydantic_rejects() -> None:
    # JSON accepts a lone surrogate in an object key; Pydantic does not
    tools = [
        ToolInfo(
            name="f",
            description="f",
            parameters=ToolParams(properties={"value": ToolParam(type="object")}),
        )
    ]
    call = parse_tool_call("1", "f", '{"value": {"\\ud800": ["x"]}}', tools)
    assert call.parse_error is None
    assert await routed(call, "f", value="*")
    assert await routed(
        make_tool_call("f", value=[call.arguments["value"]]), "f", value="*"
    )


@pytest.mark.parametrize(
    "param_type,arguments",
    [
        ("object", '2024-01-01: blocked\n"2024-01-01": allowed'),
        ("object", 'outer:\n  2024-01-01: blocked\n  "2024-01-01": allowed'),
        ("array", '- 2024-01-01: blocked\n  "2024-01-01": allowed'),
        ("object", '!!binary YQ==: blocked\n"a": allowed'),
    ],
)
async def test_policy_arguments_refuse_parsed_key_collisions(
    param_type: Literal["object", "array"], arguments: str
) -> None:
    # the parser's YAML fallback can produce a key that converts to another key
    tools = [
        ToolInfo(
            name="f",
            description="f",
            parameters=ToolParams(properties={"value": ToolParam(type=param_type)}),
        )
    ]
    call = parse_tool_call("1", "f", arguments, tools)
    assert call.parse_error is None
    with pytest.raises(ValueError, match="two object keys"):
        await routed(call, "f", value="*allowed*")


async def test_policy_legacy_argument_form() -> None:
    patterns = ["computer(action='key'", "computer(action='left_click'"]
    assert await routed(make_tool_call("computer", action="key", text="a"), patterns)
    assert await routed(make_tool_call("computer", action="left_click"), patterns)

    # the value and the function are matched whole, as they were in the call text
    call = make_tool_call("computer", action="left_click_drag")
    assert not await routed(call, patterns)
    assert not await routed(make_tool_call("computer_use", action="key"), patterns)

    # `)` closes the argument list
    assert await routed(make_tool_call("bash", cmd="ls"), "bash(cmd='ls')")
    call = make_tool_call("bash", cmd="ls", timeout=10)
    assert not await routed(call, "bash(cmd='ls')")

    # the value is a glob
    assert await routed(make_tool_call("bash", cmd="rm -rf /"), "bash(cmd='rm *'")

    # names with `-` and `.` (bridged and MCP tools) are matched exactly
    pattern = "my-server.read_file(path='a.txt'"
    assert await routed(make_tool_call("my-server.read_file", path="a.txt"), pattern)
    assert not await routed(
        make_tool_call("my-server.read_files", path="a.txt"), pattern
    )

    # quoted values matched strings only
    for value in (10, True, ["key"], None):
        call = make_tool_call("computer", action=value)
        assert not await routed(call, "computer(action='*'")
    assert not await routed(make_tool_call("f", timeout=10), "f(timeout='10'")


async def test_policy_case_and_separator_rules_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # fnmatch ignores case through the platform's normcase; use Windows' here
    monkeypatch.setattr(fnmatch, "os", SimpleNamespace(path=ntpath))

    assert await routed(make_tool_call("computer", action="key"), "Computer")
    # except in the legacy form, open or closed
    assert not await routed(
        make_tool_call("computer", action="key"), "Computer(action='key'"
    )
    assert not await routed(
        make_tool_call("Computer", action="key"), "computer(action='key')"
    )
    call = make_tool_call("computer", action="KEY")
    assert not await routed(call, "computer", action="key")
    assert not await routed(call, "computer(action='key'")
    assert await routed(call, "computer(action='KEY'")

    # path separators in argument values are literal
    call = make_tool_call("read_file", path="C:\\data\\secret.txt")
    assert not await routed(call, "read_file(path='C:/data/*'")
    assert not await routed(call, "read_file", path="C:/data/*")


@pytest.mark.parametrize(
    "tools",
    [
        "bash(cmd='ls', timeout=10)",
        "computer(action='key', custom_tool",
        "custom_tool, computer(action='key'",
        "computer(*'key'*",
        'bash(cmd="ls"',
        "bash(cmd='it\\'s'",
        "bash(cmd='ls'), python",
        "computer*(action='key'",
        "computer*(action='key')",
        "comput?r(action='key'",
        "comput?r(action='key')",
        "[c]omputer(action='key'",
        "computer[s](action='key')",
    ],
)
def test_policy_refuses_other_argument_forms(tools: str) -> None:
    with pytest.raises(ValueError, match="'arguments'"):
        ApprovalPolicy(auto_approver(), tools)


def test_saved_policy_config_with_refused_pattern_raises() -> None:
    # a log's saved config still parses, but eval_retry() rebuilds the policies
    saved = {"approvers": [{"name": "auto", "tools": "bash(cmd='rm"}]}
    config = ApprovalPolicyConfig.model_validate(saved)
    assert config.approvers[0].arguments is None
    with pytest.raises(ValueError, match="'arguments'"):
        approval_policies_from_config(config)

    saved = {"approvers": [{"name": "auto", "tools": "computer(action='key'"}]}
    [policy] = approval_policies_from_config(ApprovalPolicyConfig.model_validate(saved))
    assert policy.arguments is None


def test_policy_refuses_legacy_form_with_arguments() -> None:
    with pytest.raises(ValueError, match="'arguments'"):
        ApprovalPolicy(auto_approver(), "computer(action='key'", {"text": "*"})


def test_policy_arguments_from_config(tmp_path: Path) -> None:
    config = tmp_path / "approval.yaml"
    config.write_text(
        "approvers:\n"
        "  - name: auto\n"
        "    tools: computer\n"
        "    arguments: {action: key}\n"
        "    decision: reject\n"
    )
    policies = read_approval_policies(config.as_posix())
    assert policies[0].arguments == {"action": "key"}

    round_trip = config_from_approval_policies(policies).approvers[0]
    assert round_trip.arguments == {"action": "key"}
    assert round_trip.params == {"decision": "reject"}


if __name__ == "__main__":
    test_approve_escalate()


async def test_raising_viewer_rejects_call() -> None:
    from inspect_ai.log._transcript import Transcript, init_transcript, transcript
    from inspect_ai.model._call_tools import execute_tools
    from inspect_ai.model._chat_message import ChatMessageAssistant
    from inspect_ai.tool._tool_def import ToolDef

    def raising_viewer(call: ToolCall) -> ToolCallView:
        raise KeyError("missing")

    init_transcript(Transcript())
    calls: list[ToolCall] = []
    call = ToolCall(id="1", function="addition", arguments={"x": 1, "y": 1})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [ToolDef(addition(), viewer=raising_viewer)],
        approval=[ApprovalPolicy(recording_approver(calls), "*")],
    )

    # the approver was not asked to decide on a fallback rendering
    assert calls == []
    message = messages[-1]
    assert isinstance(message, ChatMessageTool)
    assert message.error is not None
    assert message.error.type == "approval"
    assert "viewer for tool 'addition' failed" in message.error.message

    # the rejection is in the log
    approvals = [e for e in transcript().events if isinstance(e, ApprovalEvent)]
    assert len(approvals) == 1
    assert approvals[0].decision == "reject"
    assert approvals[0].view is None
