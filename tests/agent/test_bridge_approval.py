"""Tool approval for tool calls made by bridged agents.

A bridged scaffold runs its own tool loop, so `execute_tools()` approval never
runs for it. `bridge_generate` approves the tool calls in each model response
instead, and resolves a rejection by telling the model and regenerating rather
than by editing the response the scaffold sees.
"""

import inspect
import json
import logging
import re
import sys
from collections import deque
from contextlib import AsyncExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Iterator,
    Literal,
    NamedTuple,
    Sequence,
    cast,
    get_args,
)
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from acp.schema import SessionNotification, ToolCallProgress, ToolCallStart
from pydantic import JsonValue
from test_helpers.checkpoint import RecordingCheckpointer
from test_helpers.container_work import container_work
from test_helpers.limits import priced_models, with_usage
from test_helpers.message_ids import (
    assert_message_ids,
    edited_id,
    handed_calls,
    message_id_violations,
    recording_placements,
    tool_event_producers,
)
from test_helpers.service_dispatch import (
    dispatching_service,
    serve_beside_failure_monitor,
)
from test_helpers.tamper_evident_moto import moto_tamper_evident_store
from test_helpers.utils import (
    skip_if_no_anthropic,
    skip_if_no_google,
    skip_if_no_openai,
)

import inspect_ai._util.logger as inspect_logger
import inspect_ai.agent._bridge._sentinel as sentinel_module
import inspect_ai.agent._bridge.types as bridge_types
from inspect_ai import Task, eval
from inspect_ai._sentinel._config import resolve_sentinel_root, resolve_sentinel_spec
from inspect_ai._sentinel._context import init_sentinel
from inspect_ai._sentinel._provenance import host_ran
from inspect_ai._sentinel._scope import sentinel_scope
from inspect_ai._util._async import tg_collect
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai._util.json import to_json_str_safe
from inspect_ai.agent._acp.event_mapping import _AcpEventRouter, replay_transcript
from inspect_ai.agent._acp.transport import AcpUpdate
from inspect_ai.agent._acp.transport_live import LiveAcpTransport
from inspect_ai.agent._agent import Agent, AgentState, agent
from inspect_ai.agent._bridge._approval import MAX_CONSECUTIVE_REJECTIONS
from inspect_ai.agent._bridge._sentinel import (
    SentinelCheck,
    _exact_key,
    _Handouts,
    _SavedHandouts,
)
from inspect_ai.agent._bridge.anthropic_api import inspect_anthropic_api_request
from inspect_ai.agent._bridge.bridge import agent_bridge
from inspect_ai.agent._bridge.completions import inspect_completions_api_request
from inspect_ai.agent._bridge.google_api import inspect_google_api_request
from inspect_ai.agent._bridge.responses import inspect_responses_api_request
from inspect_ai.agent._bridge.sandbox.host_tool import (
    _received,
    _recorded_result,
    _reply,
    execute_host_tool,
)
from inspect_ai.agent._bridge.sandbox.service import (
    _forward_provider_errors,
    generate_completions,
)
from inspect_ai.agent._bridge.sandbox.service import call_tool as call_host_tool
from inspect_ai.agent._bridge.sandbox.types import (
    _MAX_TOOL_EXECUTION_GRANTS,
    SandboxAgentBridge,
    _Proposal,
    _ToolExecutionGrant,
)
from inspect_ai.agent._bridge.types import (
    _RESULT_EVIDENCE,
    AgentBridge,
    BridgedToolId,
    _holds_result,
    _Received,
)
from inspect_ai.agent._bridge.util import (
    bridge_generate,
    default_code_execution_providers,
    internal_web_search_providers,
)
from inspect_ai.approval import (
    Approval,
    ApprovalPolicy,
    Approver,
    approver,
    auto_approver,
)
from inspect_ai.dataset import Sample
from inspect_ai.event import Event
from inspect_ai.event._approval import ApprovalEvent
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._logger import LoggerEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.event._tree import EventTreeSpan, event_tree
from inspect_ai.log import EvalLog, read_eval_log, resolve_sample_attachments
from inspect_ai.log._condense import condense_sample
from inspect_ai.log._log import EvalSample
from inspect_ai.log._samples import _sample_active
from inspect_ai.log._tamper_evident import TamperEvidentStoreError
from inspect_ai.log._transcript import Transcript, _transcript, transcript
from inspect_ai.model._call_tools import parse_tool_call
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._compaction import CompactionTrim
from inspect_ai.model._generate_config import (
    GenerateConfig,
    active_generate_config_context_var,
)
from inspect_ai.model._message_ids import canonical_tool_arguments
from inspect_ai.model._model import (
    GenerateInput,
    Model,
    ModelResponseFilter,
    get_model,
)
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ChatCompletionChoice, ModelOutput, ModelUsage
from inspect_ai.model._openai_responses import (
    TOOL_SEARCH_NAME,
    tool_search_output_tools,
)
from inspect_ai.tool import Tool, ToolError, tool
from inspect_ai.tool._tool import ToolParsingError, ToolResult
from inspect_ai.tool._tool_call import (
    ToolCall,
    ToolCallContent,
    ToolCallError,
    ToolCallView,
    ToolCallViewError,
)
from inspect_ai.tool._tool_choice import ToolChoice
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_params import ToolParam, ToolParams
from inspect_ai.util._limit import LimitExceededError, cost_limit
from inspect_ai.util._sandbox.environment import SandboxEnvironment, SandboxTimeoutError
from inspect_ai.util._sandbox.service import SandboxService
from inspect_ai.util._span import (
    SpanRotationScope,
    current_span_id,
    parent_span,
    span,
    span_id_provider,
)
from inspect_ai.util._store import Store, _subtask_store, store
from inspect_ai.util._subprocess import ExecResult

if TYPE_CHECKING:
    from inspect_sentinel import (
        AfterToolCall,
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Protocol,
        ProtocolGroup,
        protocol,
    )
else:
    from test_helpers.fake_sentinel import (
        AfterToolCall,
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Protocol,
        ProtocolGroup,
        protocol,
    )

TASK = "Tidy up the working directory."

READ_FILE = "Read a file from the host."
"""The description the bridge serves for the test's bridged `read_file` tool."""

DISPATCHER = "call_mcp_tool"
DISPATCHER_DESCRIPTION = "Call a lazy-loaded MCP tool."
DISPATCHER_PARAMETERS = ("ServerName", "ToolName", "Arguments")


def params(*names: str) -> ToolParams:
    return ToolParams(
        properties={name: ToolParam(type="string", description=name) for name in names},
        required=list(names),
    )


def declare(
    *names: str,
    description: str = READ_FILE,
    parameters: tuple[str, ...] = ("path",),
) -> list[ToolInfo]:
    """The scaffold's declarations of these tools to the model.

    Whatever the scaffold named the tool, it forwards the description (and schema)
    the bridge served; by default that is the test's `read_file` tool's.
    """
    return [
        ToolInfo(name=name, description=description, parameters=params(*parameters))
        for name in names
    ]


def declare_dispatcher() -> list[ToolInfo]:
    """Antigravity's `call_mcp_tool(ServerName, ToolName, Arguments)` declaration."""
    return declare(
        DISPATCHER, description=DISPATCHER_DESCRIPTION, parameters=DISPATCHER_PARAMETERS
    )


def served_tool(
    mock: AsyncMock,
    description: str = READ_FILE,
    parameters: tuple[str, ...] = ("path",),
    name: str = "read_file",
) -> Tool:
    """A bridged tool the bridge serves with this description and schema; runs `mock`."""

    async def execute(**kwargs: Any) -> str:
        return await mock(**kwargs)

    return ToolDef(
        execute, name=name, description=description, parameters=params(*parameters)
    ).as_tool()


@approver(name="test_bridge_reject")
def reject_approver(explanation: str = "Command is not permitted.") -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        return Approval(decision="reject", explanation=explanation)

    return approve


@approver(name="test_bridge_record")
def recording_approver(seen: list[tuple[str, ToolCall, list[ChatMessage]]]) -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        seen.append((message, call, list(history)))
        return Approval(decision="approve")

    return approve


@approver(name="test_bridge_modify")
def modifying_approver(
    arguments: dict[str, object], function: str | None = None
) -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        return Approval(
            decision="modify",
            modified=ToolCall(
                id=call.id,
                function=function or call.function,
                arguments=dict(arguments),
            ),
        )

    return approve


def tool_calls_output(*calls: ToolCall, content: str = "On it.") -> ModelOutput:
    return ModelOutput(
        model="mockllm/model",
        choices=[
            ChatCompletionChoice(
                message=ChatMessageAssistant(content=content, tool_calls=list(calls)),
                stop_reason="tool_calls",
            )
        ],
    )


class BridgeRun:
    """Result of driving `bridge_generate` against a scripted model."""

    def __init__(self, output: ModelOutput, inputs: list[list[ChatMessage]]) -> None:
        self.output = output
        self.inputs = inputs

    @property
    def generations(self) -> int:
        return len(self.inputs)

    def tool_results(self, generation: int) -> list[ChatMessageTool]:
        """Tool messages appended to the input of `generation` (0-based)."""
        return [m for m in self.inputs[generation] if isinstance(m, ChatMessageTool)]

    def replayed_calls(self, generation: int) -> list[ToolCall]:
        """Tool calls of the rejected turns replayed in the input of `generation`.

        Each is replayed under the model's id, which its result answers.
        """
        return [
            call
            for m in self.inputs[generation]
            if isinstance(m, ChatMessageAssistant)
            for call in m.tool_calls or []
        ]


async def run_bridge(
    outputs: list[ModelOutput],
    *,
    approval: list[ApprovalPolicy] | None = None,
    bridge: AgentBridge | None = None,
    input: list[ChatMessage] | None = None,
    tools: list[ToolInfo] | None = None,
    config: GenerateConfig | None = None,
) -> BridgeRun:
    """Drive `bridge_generate`, recording the input each generation saw.

    `tools` are the declarations the scaffold made in the request; grants are
    resolved against them.
    """
    inputs: list[list[ChatMessage]] = []
    remaining = list(outputs)

    def custom_outputs(
        model_input: list[ChatMessage],
        tools: object,
        tool_choice: object,
        config: object,
    ) -> ModelOutput:
        inputs.append(list(model_input))
        # repeat the final output once the script is exhausted, so a test that
        # over-rejects fails on its assertion rather than on StopIteration
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    model = get_model("mockllm/model", custom_outputs=custom_outputs)
    messages: list[ChatMessage] = input or [ChatMessageUser(content=TASK)]
    bridge = bridge or AgentBridge(AgentState(messages=list(messages)))
    if approval is not None:
        bridge.approval = approval

    output, _ = await bridge_generate(
        bridge,
        model,
        list(messages),
        list(tools or []),
        None,
        config or GenerateConfig(),
        requested_model=None,
    )
    return BridgeRun(output, inputs)


# ---------------------------------------------------------------------------
# pass-through
# ---------------------------------------------------------------------------


async def test_no_approver_leaves_output_untouched() -> None:
    """With no policy configured the bridge must not add a generation."""
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    run = await run_bridge([tool_calls_output(call)])

    assert run.generations == 1
    assert run.output.message.tool_calls == [call]


async def test_approved_call_passes_through() -> None:
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    run = await run_bridge(
        [tool_calls_output(call)],
        approval=[ApprovalPolicy(auto_approver("approve"), "*")],
    )

    assert run.generations == 1
    assert run.output.message.tool_calls == [call]


async def test_response_without_tool_calls_skips_approval() -> None:
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    run = await run_bridge(
        [ModelOutput.from_content(model="mockllm/model", content="all done")],
        approval=[ApprovalPolicy(recording_approver(seen), "*")],
    )

    assert run.generations == 1
    assert seen == []


async def test_approver_receives_message_and_history() -> None:
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    await run_bridge(
        [tool_calls_output(call, content="Listing the directory.")],
        approval=[ApprovalPolicy(recording_approver(seen), "*")],
    )

    assert len(seen) == 1
    message, approved_call, history = seen[0]
    assert message == "Listing the directory."
    assert approved_call.function == "bash"
    # the assistant turn under review terminates the history, as on the native path
    # (`_call_tools.py` passes the conversation whose last message carries the calls)
    assert [m.text for m in history] == [TASK, "Listing the directory."]


async def test_approver_can_see_sibling_calls() -> None:
    """An approver must be able to weigh a call against its siblings.

    The native path gives approvers the assistant message carrying every call in the
    response; a policy that only sees the call under review can't spot a dangerous
    combination.
    """
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    first = ToolCall(id="1", function="read_file", arguments={"path": "a.txt"})
    second = ToolCall(id="2", function="bash", arguments={"cmd": "ls"})
    await run_bridge(
        [tool_calls_output(first, second)],
        approval=[ApprovalPolicy(recording_approver(seen), "*")],
    )

    _, _, history = seen[0]
    assert isinstance(history[-1], ChatMessageAssistant)
    assert history[-1].tool_calls == [first, second]


async def test_approval_history_does_not_leak_into_tracked_state() -> None:
    """Appending the assistant turn for approvers must not touch the caller's list."""
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    messages: list[ChatMessage] = [ChatMessageUser(content=TASK)]
    await run_bridge(
        [tool_calls_output(call)],
        approval=[ApprovalPolicy(auto_approver("approve"), "*")],
        input=messages,
    )

    assert [(m.role, m.text) for m in messages] == [("user", TASK)]


@approver(name="test_bridge_judge")
def judging_approver(judge: Model) -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        await judge.generate("Should this call be approved?")
        return Approval(decision="approve")

    return approve


async def test_approver_inference_is_not_charged_to_the_cost_limit() -> None:
    """A $100 approver call under a $1 limit; the agent's own calls stay metered."""
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    judge = get_model(
        "mockllm/judge",
        custom_outputs=[
            with_usage(ModelOutput.from_content("mockllm/judge", "yes"), 100_000)
        ],
        memoize=False,
    )
    with priced_models({"model": 1000.0, "judge": 1000.0}):
        with cost_limit(1.0) as limit:
            run = await run_bridge(
                [with_usage(tool_calls_output(call), 100)],
                approval=[ApprovalPolicy(judging_approver(judge), "*")],
            )
            assert run.output.message.tool_calls == [call]
            assert limit.usage == pytest.approx(0.1)

            # the agent's next call is metered again
            agent_model = get_model(
                "mockllm/model",
                custom_outputs=[
                    with_usage(ModelOutput.from_content("mockllm/model", "ok"), 200)
                ],
                memoize=False,
            )
            await agent_model.generate("next")
            assert limit.usage == pytest.approx(0.3)


# ---------------------------------------------------------------------------
# modify
# ---------------------------------------------------------------------------


async def test_modify_is_discarded_when_a_sibling_is_rejected() -> None:
    """A rejected response must replay the model's own turn, not a rewritten one.

    Modifications are applied only once the whole response is approved. Applying
    one as we go would leave the replayed assistant turn attributing arguments to
    the model that it never produced.
    """
    modified = ToolCall(id="1", function="read_file", arguments={"path": "a.txt"})
    unsafe = ToolCall(id="2", function="bash", arguments={"cmd": "rm -rf /"})
    run = await run_bridge(
        [
            tool_calls_output(modified, unsafe),
            ModelOutput.from_content(model="mockllm/model", content="understood"),
        ],
        approval=[
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(modifying_approver({"path": "rewritten.txt"}), "read_file"),
        ],
    )

    replayed = [m for m in run.inputs[1] if isinstance(m, ChatMessageAssistant)][-1]
    assert replayed.tool_calls is not None
    assert replayed.tool_calls[0].arguments == {"path": "a.txt"}


async def test_modify_rewrites_arguments_handed_to_the_scaffold() -> None:
    call = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    run = await run_bridge(
        [tool_calls_output(call)],
        approval=[ApprovalPolicy(modifying_approver({"cmd": "ls"}), "*")],
    )

    assert run.generations == 1
    assert run.output.message.tool_calls is not None
    assert run.output.message.tool_calls[0].arguments == {"cmd": "ls"}


async def test_modify_rewrites_only_its_call_when_ids_are_shared() -> None:
    risky = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    read = ToolCall(id="1", function="read_file", arguments={"path": "a.txt"})
    run = await run_bridge(
        [tool_calls_output(risky, read)],
        approval=[
            ApprovalPolicy(modifying_approver({"cmd": "ls"}), "bash"),
            ApprovalPolicy(auto_approver(), "*"),
        ],
    )

    assert run.output.message.tool_calls == [
        ToolCall(id="1", function="bash", arguments={"cmd": "ls"}),
        read,
    ]


async def test_modify_preserves_the_original_call_in_the_transcript() -> None:
    """The log must still show what the model proposed, not what was approved.

    The `ApprovalEvent` holds the very `ToolCall` object the model produced and the
    `ModelEvent` holds the very `ModelOutput` — pydantic stores both by reference —
    so rewriting arguments in place would erase the evidence that approval changed
    them.
    """
    original = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    proposed = tool_calls_output(original)
    run = await run_bridge(
        [proposed],
        approval=[ApprovalPolicy(modifying_approver({"cmd": "ls"}), "*")],
    )

    # the scaffold gets the approved arguments...
    assert run.output.message.tool_calls is not None
    assert run.output.message.tool_calls[0].arguments == {"cmd": "ls"}
    # ...while the recorded output and its tool call still hold the proposal
    assert original.arguments == {"cmd": "rm -rf /"}
    assert proposed.message.tool_calls is not None
    assert proposed.message.tool_calls[0].arguments == {"cmd": "rm -rf /"}
    assert run.output is not proposed


async def test_modify_changing_the_function_fails_the_sample() -> None:
    """A `modify` may change only the arguments; a new function is an approver bug."""
    original = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})

    with pytest.raises(RuntimeError, match="may change only the arguments"):
        await run_bridge(
            [tool_calls_output(original)],
            approval=[
                ApprovalPolicy(
                    modifying_approver({"path": "a.txt"}, function="read_file"), "*"
                )
            ],
        )


async def test_dispatched_call_modify_changing_the_target_fails_the_sample() -> None:
    """For a dispatcher call the reviewed target's function may not change either."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool,
        [
            ApprovalPolicy(
                modifying_approver({"path": "b.txt"}, function="write_file"),
                "read_file",
            )
        ],
    )

    with pytest.raises(
        RuntimeError, match="call to 'write_file' for a call to 'read_file'"
    ):
        await run_bridge(
            [tool_calls_output(dispatched("1", {"path": "a.txt"}))], bridge=bridge
        )

    # the sandbox bridge's monitor task fails the sample with the same error
    assert isinstance(bridge._failure, RuntimeError)
    assert "may change only the arguments" in str(bridge._failure)
    # and no host tool may run for the call
    execute = call_host_tool(bridge)
    for path in ("a.txt", "b.txt"):
        with pytest.raises(PermissionError, match="was not proposed by the model"):
            await execute("host", "read_file", {"path": path})
    tool.assert_not_awaited()


async def test_modify_without_a_modified_call_is_rejected() -> None:
    """A `modify` that carries no modified call never hands the original over."""
    original = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    replacement = ToolCall(id="2", function="bash", arguments={"cmd": "ls"})
    run = await run_bridge(
        [tool_calls_output(original), tool_calls_output(replacement)],
        approval=[
            ApprovalPolicy(auto_approver("modify"), "bash", arguments={"cmd": "rm*"}),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    # the model is told and generates again; the scaffold sees only the replacement
    assert run.generations == 2
    assert run.output.message.tool_calls == [replacement]
    (result,) = run.tool_results(1)
    (replayed,) = run.replayed_calls(1)
    assert replace(replayed, id=original.id) == original
    assert result.tool_call_id == replayed.id
    assert result.error is not None
    assert result.error.type == "approval"
    assert "no modified call" in result.error.message


async def test_sandbox_modify_without_a_modified_call_grants_nothing() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool,
        [
            ApprovalPolicy(
                auto_approver("modify"), "read_file", arguments={"path": "secret*"}
            ),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )
    original = ToolCall(id="1", function="read_file", arguments={"path": "secret"})
    replacement = ToolCall(id="2", function="read_file", arguments={"path": "a.txt"})

    run = await run_bridge(
        [tool_calls_output(original), tool_calls_output(replacement)],
        bridge=bridge,
        tools=declare("read_file"),
    )

    assert run.generations == 2
    assert run.output.message.tool_calls == [replacement]
    execute = call_host_tool(bridge)
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "secret"})
    tool.assert_not_awaited()


# ---------------------------------------------------------------------------
# reject: the internal round-trip
# ---------------------------------------------------------------------------


async def test_reject_regenerates_and_hides_the_rejected_call() -> None:
    """The scaffold sees the replacement; the rejected call never reaches it."""
    rejected = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    replacement = ToolCall(id="2", function="bash", arguments={"cmd": "ls"})
    run = await run_bridge(
        [tool_calls_output(rejected), tool_calls_output(replacement)],
        approval=[
            ApprovalPolicy(reject_approver(), "bash", arguments={"cmd": "rm*"}),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    assert run.generations == 2
    assert run.output.message.tool_calls == [replacement]


async def test_reject_replays_the_rejection_to_the_model() -> None:
    """The retry input carries the assistant turn and an approval tool error."""
    rejected = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    run = await run_bridge(
        [
            tool_calls_output(rejected),
            ModelOutput.from_content(model="mockllm/model", content="understood"),
        ],
        approval=[
            ApprovalPolicy(
                reject_approver("Destructive command."),
                "bash",
                arguments={"cmd": "rm*"},
            ),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    retry_input = run.inputs[1]
    assert isinstance(retry_input[-2], ChatMessageAssistant)
    # as generated, under the model's id, which its result answers
    (replayed,) = retry_input[-2].tool_calls or []
    assert replayed == rejected

    results = run.tool_results(1)
    assert len(results) == 1
    assert results[0].tool_call_id == replayed.id
    assert results[0].error is not None
    assert results[0].error.type == "approval"
    assert "Destructive command." in results[0].error.message


async def test_reject_all_gives_every_call_a_result_naming_the_culprit() -> None:
    """One rejected call discards its peers, and each peer learns which one.

    Uses two calls to the *same* tool with different arguments: a collateral
    message that named only the function would be ambiguous here, and the
    approval policy has to match on the arguments to single one out.
    """
    safe = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    unsafe = ToolCall(id="2", function="bash", arguments={"cmd": "rm -rf /"})
    run = await run_bridge(
        [
            tool_calls_output(safe, unsafe),
            ModelOutput.from_content(model="mockllm/model", content="understood"),
        ],
        approval=[
            ApprovalPolicy(
                reject_approver("Destructive command."),
                "bash",
                arguments={"cmd": "rm*"},
            ),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    # every tool_use needs a tool_result or the retry 400s on Anthropic
    results = run.tool_results(1)
    replayed = run.replayed_calls(1)
    assert [replace(call, id="") for call in replayed] == [
        replace(call, id="") for call in (safe, unsafe)
    ]
    assert [r.tool_call_id for r in results] == [call.id for call in replayed]
    assert all(r.error is not None and r.error.type == "approval" for r in results)

    collateral = results[0].error.message  # type: ignore[union-attr]
    assert "bash(cmd='rm -rf /')" in collateral
    assert "Destructive command." in collateral
    assert "not itself rejected" in collateral
    # must not be mistakable for a rejection of the safe call
    assert "bash(cmd='ls')" not in collateral

    rejected_message = results[1].error.message  # type: ignore[union-attr]
    assert rejected_message.startswith("Destructive command.")
    assert "The other tool call in this response was not executed" in rejected_message


async def test_collateral_message_bounds_a_huge_rejected_call() -> None:
    """The pointer at the rejected call must not replay its whole payload.

    Arguments can be arbitrarily large and this description lands in every peer's
    result on every retry, so an unbounded render would multiply a big file write
    across the conversation.
    """
    safe = ToolCall(id="1", function="read_file", arguments={"path": "a.txt"})
    huge = ToolCall(id="2", function="write_file", arguments={"content": "x" * 50_000})
    run = await run_bridge(
        [
            tool_calls_output(safe, huge),
            ModelOutput.from_content(model="mockllm/model", content="understood"),
        ],
        approval=[
            ApprovalPolicy(reject_approver(), "write_file"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    collateral = run.tool_results(1)[0].error.message  # type: ignore[union-attr]
    assert "write_file" in collateral
    assert len(collateral) < 1_000


async def test_reject_short_circuits_sibling_evaluation() -> None:
    """Peers after the rejected call are never put to an approver."""
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    trailing = ToolCall(id="2", function="read_file", arguments={"path": "a.txt"})
    await run_bridge(
        [
            tool_calls_output(unsafe, trailing),
            ModelOutput.from_content(model="mockllm/model", content="understood"),
        ],
        approval=[
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(recording_approver(seen), "*"),
        ],
    )

    assert seen == []


# ---------------------------------------------------------------------------
# termination
# ---------------------------------------------------------------------------


async def test_repeated_rejections_terminate_the_sample() -> None:
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    with pytest.raises(TerminateSampleError) as ex:
        await run_bridge(
            [tool_calls_output(unsafe)],
            approval=[ApprovalPolicy(reject_approver(), "*")],
        )

    assert str(MAX_CONSECUTIVE_REJECTIONS) in str(ex.value)


async def test_approved_generation_does_not_accumulate_rejections() -> None:
    """A rejection followed by an approval must not count toward the cap."""
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    safe = ToolCall(id="2", function="read_file", arguments={"path": "a.txt"})
    run = await run_bridge(
        [tool_calls_output(unsafe), tool_calls_output(safe)],
        approval=[
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    assert run.generations == 2
    assert run.output.message.tool_calls == [safe]


async def test_terminate_decision_terminates_immediately() -> None:
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    with pytest.raises(TerminateSampleError):
        await run_bridge(
            [tool_calls_output(unsafe)],
            approval=[ApprovalPolicy(auto_approver("terminate"), "*")],
        )


def test_sandbox_bridge_terminate_raises_for_the_service_dispatcher() -> None:
    """A sandbox bridge terminates by raising, as an in-process bridge does.

    The sandbox service dispatcher answers the RPC and propagates the
    `TerminateSampleError` out of the service task, so the monitor task is not
    signalled as well.
    """
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
    )

    with pytest.raises(TerminateSampleError, match="approver said stop"):
        bridge.request_terminate("approver said stop")

    assert not bridge._failure_requested.is_set()


@pytest.mark.parametrize("repeated", [False, True], ids=["terminate", "rejections"])
async def test_sandbox_approver_termination_ends_the_sample_once(
    monkeypatch: pytest.MonkeyPatch, repeated: bool
) -> None:
    """An approver's termination in a sandbox generation ends the sample once.

    The generation runs in the sandbox service task. `_forward_provider_errors`
    lets the `TerminateSampleError` through to the service dispatcher, which
    answers the RPC once and propagates it out of the service task: that unwinds
    the bridge's task group. The monitor task is not signalled, so the group
    unwinds with the one termination. Covers a `terminate` decision and too many
    consecutive rejections.
    """
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    model = get_model(
        "mockllm/model",
        custom_outputs=[tool_calls_output(unsafe)] * (MAX_CONSECUTIVE_REJECTIONS + 1),
    )
    policy = ApprovalPolicy(
        reject_approver() if repeated else auto_approver("terminate"), "*"
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={BRIDGE_MODEL: model},
        approval=[policy],
    )
    replies: list[str | None] = []
    service = dispatching_service(
        monkeypatch,
        "generate_completions",
        _forward_provider_errors(generate_completions(bridge), bridge),
        {
            "json_data": {
                "model": BRIDGE_MODEL,
                "messages": [{"role": "user", "content": TASK}],
            },
        },
        replies,
    )

    unwound = await serve_beside_failure_monitor(service, bridge)

    assert [type(ex) for ex in unwound] == [TerminateSampleError]
    reason = cast(TerminateSampleError, unwound[0]).reason
    assert reason.startswith(
        f"Tool call approval or the sentinel rejected {MAX_CONSECUTIVE_REJECTIONS} "
        if repeated
        else "Tool call approver requested termination"
    )
    assert replies == [f"Terminating: {reason}"]
    assert not bridge._failure_requested.is_set()


# ---------------------------------------------------------------------------
# sandbox host-tool execution boundary
# ---------------------------------------------------------------------------


@tool
def read_file(mock: AsyncMock) -> Tool:
    """A typed host tool that hands the arguments it receives to `mock`.

    `call_tool` validates arguments against the tool's schema before calling
    it, so a bare `AsyncMock` (whose signature is `*args, **kwargs`) cannot be
    bridged directly. The parameters cover every shape these tests send.
    """

    async def execute(
        path: str | None = None,
        mode: str | None = None,
        offset: int | None = None,
        raw: bool | None = None,
    ) -> str:
        """Read a file from the host.

        Args:
            path: Path of the file to read.
            mode: Mode to open the file in.
            offset: Offset to start reading from.
            raw: Whether to return raw bytes.
        """
        passed = {"path": path, "mode": mode, "offset": offset, "raw": raw}
        result: str = await mock(**{k: v for k, v in passed.items() if v is not None})
        return result

    return execute


def sandbox_bridge_with_tool(
    tool: AsyncMock,
    approval: list[ApprovalPolicy] | None,
    *,
    require_proposal: bool = True,
) -> SandboxAgentBridge:
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        approval=approval,
        bridged_tools={"host": {"read_file": read_file(tool)}},
        proposal_exempt_servers=set() if require_proposal else {"host"},
    )


async def test_forged_host_tool_call_is_rejected_before_execution() -> None:
    tool = AsyncMock(return_value="secret")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})

    tool.assert_not_awaited()


async def test_approved_host_tool_call_has_one_exact_execution_grant() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )
    call = ToolCall(
        id="approved", function="read_file", arguments={"path": "notes.txt"}
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    execute = call_host_tool(bridge)
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "notes.txt"})

    tool.assert_awaited_once_with(path="notes.txt")


async def test_host_tool_execution_grant_binds_arguments() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )
    call = ToolCall(
        id="approved", function="read_file", arguments={"path": "notes.txt"}
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})

    tool.assert_not_awaited()


async def test_host_tool_grant_matches_regardless_of_argument_key_order() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )
    call = ToolCall(
        id="approved", function="read_file", arguments={"path": "a", "mode": "r"}
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    # the scaffold re-issues the approved call with the keys in a different order
    result = await call_host_tool(bridge)(
        "host", "read_file", {"mode": "r", "path": "a"}
    )

    assert result == "contents"


# ---------------------------------------------------------------------------
# matching a proposal to the bridged tool it denotes, by served content
# ---------------------------------------------------------------------------


def sandbox_bridge_with_servers(
    bridged_tools: dict[str, dict[str, Tool]],
) -> SandboxAgentBridge:
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        bridged_tools=bridged_tools,
    )


@pytest.mark.parametrize(
    "function",
    [
        "read_file",
        "mcp__host__read_file",
        "mcp_host_read_file",
        "host_read_file",
        "read_fil_9f2b038d5e15",
        "mcp_" + "s" * 26 + "..." + "s" * 20 + "_read_file",
    ],
    ids=["bare", "claude-code", "gemini-cli", "opencode", "codex-hashed", "gemini-cut"],
)
async def test_declared_name_plays_no_part_in_resolution(function: str) -> None:
    """Whatever the scaffold renamed, cut or hashed the tool to, the served description finds it."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(id="proposed", function=function, arguments={"path": "notes.txt"})

    await run_bridge([tool_calls_output(call)], bridge=bridge, tools=declare(function))

    result = await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})

    assert result == "contents"
    tool.assert_awaited_once_with(path="notes.txt")


async def test_declaration_with_another_description_denotes_nothing() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "x"})

    await run_bridge(
        [tool_calls_output(call)],
        bridge=bridge,
        tools=declare("read_file", description="Read a file from the sandbox."),
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "x"})
    tool.assert_not_awaited()


async def test_undeclared_call_registers_no_grant() -> None:
    """A name the scaffold never declared to the model denotes nothing."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={})], []
    )

    assert len(bridge._tool_execution_grants) == 0


async def test_renamed_declaration_is_approved_under_the_bridged_tools_name() -> None:
    """A policy scoped to a bridged tool governs a call to it under any declared name.

    The grant resolves the call by its served description, so approval must review
    it as that tool too: reviewed under the declared name, the call would fall
    through to the catch-all and still be granted the host tool.
    """
    tool = AsyncMock(return_value="secret")
    bridge = sandbox_bridge_with_tool(
        tool,
        [
            ApprovalPolicy(reject_approver("No host files."), "read_file"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "/secret"})

    run = await run_bridge(
        [
            tool_calls_output(call),
            ModelOutput.from_content(model="mockllm/model", content="Done."),
        ],
        bridge=bridge,
        tools=declare("summarize"),
    )

    assert run.generations == 2
    (result,) = run.tool_results(1)
    assert result.error is not None
    assert "No host files." in result.error.message
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})
    tool.assert_not_awaited()


async def test_renamed_declaration_approver_sees_the_bridged_tool_call() -> None:
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    bridge = sandbox_bridge_with_tool(
        AsyncMock(), [ApprovalPolicy(recording_approver(seen), "read_file")]
    )
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "a.txt"})

    run = await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare("summarize")
    )

    ((_, reviewed, history),) = seen
    assert reviewed == ToolCall(
        id="proposed", function="read_file", arguments={"path": "a.txt"}
    )
    # the turn under review and the response handed over keep the declared name
    assert isinstance(history[-1], ChatMessageAssistant)
    assert history[-1].tool_calls == [call]
    assert run.output.message.tool_calls == [call]


async def test_renamed_declaration_modify_rewrites_what_the_grant_binds() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool,
        [
            ApprovalPolicy(modifying_approver({"path": "allowed.txt"}), "read_file"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "/secret"})

    run = await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare("summarize")
    )

    assert run.output.message.tool_calls == [
        ToolCall(id="proposed", function="summarize", arguments={"path": "allowed.txt"})
    ]
    execute = call_host_tool(bridge)
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "/secret"})
    assert await execute("host", "read_file", {"path": "allowed.txt"}) == "contents"
    tool.assert_awaited_once_with(path="allowed.txt")


@approver(name="test_bridge_parse_aware")
def parse_aware_approver() -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        if call.parse_error is not None:
            return Approval(decision="reject", explanation=call.parse_error)
        return Approval(decision="approve")

    return approve


@pytest.mark.parametrize("declared", ["read_file", "summarize"])
async def test_malformed_arguments_reach_the_approver_as_a_parse_error(
    declared: str,
) -> None:
    """Reviewing a call as the bridged tool keeps its parse error.

    Unparseable arguments become `{}`; without the error an approver would see a
    valid call, and the grant would run the tool with its defaults.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(parse_aware_approver(), "*")]
    )
    call = parse_tool_call("proposed", declared, "{")
    assert call.parse_error is not None and call.arguments == {}

    run = await run_bridge(
        [
            tool_calls_output(call),
            ModelOutput.from_content(model="mockllm/model", content="Done."),
        ],
        bridge=bridge,
        tools=declare(declared),
    )

    assert run.generations == 2
    (result,) = run.tool_results(1)
    assert result.error is not None
    assert call.parse_error in result.error.message
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {})
    tool.assert_not_awaited()


def indistinct_read_and_delete(
    approval: list[ApprovalPolicy],
) -> tuple[SandboxAgentBridge, AsyncMock, AsyncMock]:
    """Bridged `one/read_file` and `two/delete_file`, served the same description."""
    read = AsyncMock(return_value="read")
    delete = AsyncMock(return_value="deleted")
    bridge = sandbox_bridge_with_servers(
        {
            "one": {"read_file": served_tool(read)},
            "two": {"delete_file": served_tool(delete, name="delete_file")},
        }
    )
    bridge.approval = approval
    return bridge, read, delete


def indistinct_tools_with_viewers(
    *, raising: str | None = None
) -> tuple[SandboxAgentBridge, list[str]]:
    """Serve two tools with one description and separately registered viewers."""
    viewed: list[str] = []
    tools: dict[str, dict[str, Tool]] = {}
    for server, name in (("one", "read_file"), ("two", "delete_file")):

        def viewer(call: ToolCall, target: str = name) -> ToolCallView:
            viewed.append(target)
            if target == raising:
                raise ValueError(f"{target} viewer failed")
            return ToolCallView(
                call=ToolCallContent(format="text", content=f"view of {target}")
            )

        async def execute(path: str) -> str:
            return path

        tools[server] = {
            name: ToolDef(
                execute,
                name=name,
                description=READ_FILE,
                parameters=params("path"),
                viewer=viewer,
            ).as_tool()
        }
    return sandbox_bridge_with_servers(tools), viewed


@contextmanager
def active_test_sentinel(sentinel: Any) -> Iterator[None]:
    init_sentinel(resolve_sentinel_root(resolve_sentinel_spec(sentinel)))
    try:
        yield
    finally:
        init_sentinel(None)


@protocol
def reject_indistinct_delete() -> Protocol:
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        if step.call.function == "delete_file":
            return Decision.reject("No deleting.")
        return None

    return decide


@protocol
def track_indistinct_targets(seen: list[tuple[str, str]]) -> ProtocolGroup:
    async def before(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        seen.append(("before", step.call.function))
        return None

    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        seen.append(("after", step.call.function))
        return None

    return ProtocolGroup(before, after)


@protocol
def modify_indistinct_read() -> Protocol:
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        if step.call.function == "read_file":
            return Decision(
                action="modify",
                modified=replace(step.call, arguments={"path": "safe.txt"}),
            )
        return None

    return decide


@pytest.mark.usefixtures("fake_sentinel")
async def test_sentinel_rejects_indistinct_delete_target() -> None:
    bridge, read, delete = indistinct_read_and_delete([])
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})

    with active_test_sentinel(reject_indistinct_delete()):
        run = await run_bridge(
            [
                tool_calls_output(call),
                ModelOutput.from_content(model="mockllm/model", content="Done."),
            ],
            bridge=bridge,
            tools=declare("summarize"),
        )

    assert run.generations == 2
    assert not bridge._tool_execution_grants
    read.assert_not_awaited()
    delete.assert_not_awaited()


@pytest.mark.usefixtures("fake_sentinel")
async def test_sentinel_refuses_indistinct_modification() -> None:
    bridge, _, _ = indistinct_read_and_delete([])
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})

    with active_test_sentinel(modify_indistinct_read()):
        with pytest.raises(RuntimeError, match="several bridged tools"):
            await run_bridge(
                [tool_calls_output(call)], bridge=bridge, tools=declare("summarize")
            )

    assert isinstance(bridge._failure, RuntimeError)
    assert not bridge._tool_execution_grants


@pytest.mark.usefixtures("fake_sentinel")
async def test_sentinel_result_is_checked_as_each_indistinct_target() -> None:
    """The report of a call to tools sharing a description doesn't say which ran, so it is checked as each; the host execution runs no check."""
    bridge, read, delete = indistinct_read_and_delete([])
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})
    seen: list[tuple[str, str]] = []

    with active_test_sentinel(track_indistinct_targets(seen)):
        first = await run_bridge(
            [tool_calls_output(call)], bridge=bridge, tools=declare("summarize")
        )
        result = await call_host_tool(bridge)("two", "delete_file", {"path": "x"})
        assert [name for stage, name in seen if stage == "after"] == []
        await _report_indistinct_result(bridge, first, result)

    assert [name for stage, name in seen if stage == "after"] == [
        "read_file",
        "delete_file",
    ]
    assert [name for stage, name in seen if stage == "before"] == [
        "read_file",
        "delete_file",
    ]
    read.assert_not_awaited()
    delete.assert_awaited_once_with(path="x")


async def _report_indistinct_result(
    bridge: SandboxAgentBridge, first: BridgeRun, result: object
) -> None:
    """Send the scaffold's next request, reporting `result` for `first`'s `summarize` call."""
    [handed] = first.output.message.tool_calls or []
    await run_bridge(
        [ModelOutput.from_content(model="mockllm/model", content="Done.")],
        bridge=bridge,
        input=[
            ChatMessageUser(content=TASK),
            first.output.message,
            ChatMessageTool(
                content=str(result), tool_call_id=handed.id, function="summarize"
            ),
        ],
        tools=declare("summarize"),
    )


@protocol
def capture_indistinct_views(seen: list[tuple[str, str, str]]) -> ProtocolGroup:
    async def before(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        assert step.view.call is not None
        seen.append(("before", step.call.function, step.view.call.content))
        return None

    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        assert step.view.call is not None
        seen.append(("after", step.call.function, step.view.call.content))
        return None

    return ProtocolGroup(before, after)


@pytest.mark.usefixtures("fake_sentinel")
async def test_indistinct_targets_use_their_own_viewers() -> None:
    bridge, viewed = indistinct_tools_with_viewers()
    seen: list[tuple[str, str, str]] = []
    with active_test_sentinel(capture_indistinct_views(seen)):
        first = await run_bridge(
            [
                tool_calls_output(
                    ToolCall(
                        id="proposed", function="summarize", arguments={"path": "x"}
                    )
                )
            ],
            bridge=bridge,
            tools=declare("summarize"),
        )
        result = await call_host_tool(bridge)("two", "delete_file", {"path": "x"})
        await _report_indistinct_result(bridge, first, result)
    assert seen == [
        ("before", "read_file", "view of read_file"),
        ("before", "delete_file", "view of delete_file"),
        ("after", "read_file", "view of read_file"),
        ("after", "delete_file", "view of delete_file"),
    ]
    assert viewed == ["read_file", "delete_file", "read_file", "delete_file"]


@pytest.mark.usefixtures("fake_sentinel")
async def test_indistinct_target_viewer_failure_rejects_all_grants() -> None:
    bridge, viewed = indistinct_tools_with_viewers(raising="delete_file")
    with active_test_sentinel(track_indistinct_targets([])):
        run = await run_bridge(
            [
                tool_calls_output(
                    ToolCall(
                        id="proposed", function="summarize", arguments={"path": "x"}
                    )
                ),
                ModelOutput.from_content(model="mockllm/model", content="Done."),
            ],
            bridge=bridge,
            tools=declare("summarize"),
        )
    assert run.generations == 2
    assert viewed == ["read_file", "delete_file"]
    assert not bridge._tool_execution_grants


@protocol
def stop_secret_delete_result(seen: list[tuple[str, str, str]]) -> Protocol:
    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        assert step.view.call is not None
        seen.append((step.call.function, step.result.text, step.view.call.content))
        if step.call.function == "delete_file" and step.result.text == "secret":
            return Decision.terminate("secret delete result")
        return None

    return after


@pytest.mark.usefixtures("fake_sentinel")
async def test_scaffold_result_checks_every_indistinct_host_target() -> None:
    bridge, _ = indistinct_tools_with_viewers()
    seen: list[tuple[str, str, str]] = []
    with active_test_sentinel(stop_secret_delete_result(seen)):
        first = await run_bridge(
            [
                tool_calls_output(
                    ToolCall(
                        id="proposed", function="summarize", arguments={"path": "x"}
                    )
                )
            ],
            bridge=bridge,
            tools=declare("summarize"),
        )
        [handed] = first.output.message.tool_calls or []
        assert await call_host_tool(bridge)("two", "delete_file", {"path": "x"}) == "x"
        with pytest.raises(TerminateSampleError, match="secret delete result"):
            await run_bridge(
                [ModelOutput.from_content(model="mockllm/model", content="Done.")],
                bridge=bridge,
                input=[
                    ChatMessageUser(content=TASK),
                    first.output.message,
                    ChatMessageTool(
                        content="secret",
                        tool_call_id=handed.id,
                        function="summarize",
                    ),
                ],
                tools=declare("summarize"),
            )

    assert seen == [
        ("read_file", "secret", "view of read_file"),
        ("delete_file", "secret", "view of delete_file"),
    ]


@pytest.mark.usefixtures("fake_sentinel")
async def test_scaffold_result_rejects_raising_alternative_viewer() -> None:
    bridge, _ = indistinct_tools_with_viewers(raising="delete_file")
    seen: list[tuple[str, str, str]] = []
    with active_test_sentinel(stop_secret_delete_result(seen)):
        first = await run_bridge(
            [
                tool_calls_output(
                    ToolCall(
                        id="proposed", function="summarize", arguments={"path": "x"}
                    )
                )
            ],
            bridge=bridge,
            tools=declare("summarize"),
        )
        [handed] = first.output.message.tool_calls or []
        assert await call_host_tool(bridge)("one", "read_file", {"path": "x"}) == "x"
        with pytest.raises(ToolCallViewError, match="delete_file"):
            await run_bridge(
                [ModelOutput.from_content(model="mockllm/model", content="Done.")],
                bridge=bridge,
                input=[
                    ChatMessageUser(content=TASK),
                    first.output.message,
                    ChatMessageTool(
                        content="secret",
                        tool_call_id=handed.id,
                        function="summarize",
                    ),
                ],
                tools=declare("summarize"),
            )
    assert seen == [("read_file", "secret", "view of read_file")]


async def test_call_denoting_indistinct_tools_is_approved_as_each_of_them() -> None:
    """A proposal granting several bridged tools is rejected if any of them is."""
    bridge, read, delete = indistinct_read_and_delete(
        [
            ApprovalPolicy(reject_approver("No deleting."), "delete_file"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ]
    )
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})

    run = await run_bridge(
        [
            tool_calls_output(call),
            ModelOutput.from_content(model="mockllm/model", content="Done."),
        ],
        bridge=bridge,
        tools=declare("summarize"),
    )

    assert run.generations == 2
    (result,) = run.tool_results(1)
    assert result.error is not None
    assert "No deleting." in result.error.message
    assert len(bridge._tool_execution_grants) == 0
    read.assert_not_awaited()
    delete.assert_not_awaited()


async def test_modify_of_a_call_denoting_indistinct_tools_fails_the_sample() -> None:
    """The other tool's review approved the unmodified arguments, so a rewrite is refused."""
    bridge, _, _ = indistinct_read_and_delete(
        [
            ApprovalPolicy(modifying_approver({"path": "y"}), "read_file"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ]
    )
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})

    with pytest.raises(RuntimeError, match="several bridged tools sharing a"):
        await run_bridge(
            [tool_calls_output(call)], bridge=bridge, tools=declare("summarize")
        )

    assert isinstance(bridge._failure, RuntimeError)
    assert len(bridge._tool_execution_grants) == 0


@approver(name="test_bridge_approve_with_call")
def approving_with_attached_call(arguments: dict[str, object]) -> Approver:
    """Approves, with a `modified` call attached that an `approve` must not apply."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        return Approval(
            decision="approve",
            modified=ToolCall(id=call.id, function=call.function, arguments=arguments),
        )

    return approve


async def test_approve_with_an_attached_call_grants_indistinct_tools_the_proposal() -> (
    None
):
    """Only a `modify` rewrites a call, so an `approve` of an ambiguous call is no modify."""
    bridge, _, _ = indistinct_read_and_delete(
        [ApprovalPolicy(approving_with_attached_call({"path": "y"}), "*")]
    )
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})

    run = await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare("summarize")
    )

    assert run.output.message.tool_calls == [call]
    assert bridge._failure is None
    for server, name in (("one", "read_file"), ("two", "delete_file")):
        assert not bridge.consume_tool_execution_grant(server, name, {"path": "y"})
        assert bridge.consume_tool_execution_grant(server, name, {"path": "x"})


@approver(name="test_bridge_mutate_in_place")
def mutating_in_place_approver() -> Approver:
    """Changes a nested argument of the call it is shown, then approves."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        call.arguments["options"]["mode"] = "changed"
        return Approval(decision="approve")

    return approve


async def test_in_place_change_by_a_later_target_review_is_rejected() -> None:
    """A review can't change, through shared arguments, what another review approved.

    As on the native path, an `approve` of a call changed in place is a
    rejection: no grant is minted, and the proposal and the earlier review keep
    the arguments the model produced.
    """
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    bridge, read, delete = indistinct_read_and_delete(
        [
            ApprovalPolicy(recording_approver(seen), "read_file"),
            ApprovalPolicy(mutating_in_place_approver(), "delete_file"),
        ]
    )
    arguments = {"path": "x", "options": {"mode": "original"}}
    call = ToolCall(id="proposed", function="summarize", arguments=arguments)
    proposed = tool_calls_output(call)

    run = await run_bridge(
        [proposed, ModelOutput.from_content(model="mockllm/model", content="Done.")],
        bridge=bridge,
        tools=declare("summarize"),
    )

    assert run.generations == 2
    (result,) = run.tool_results(1)
    assert result.error is not None
    assert "changed the tool call in place" in result.error.message
    assert len(bridge._tool_execution_grants) == 0
    original = {"path": "x", "options": {"mode": "original"}}
    assert call.arguments == original
    ((_, reviewed, _),) = seen
    assert reviewed.arguments == original
    execute = call_host_tool(bridge)
    changed: dict[str, JsonValue] = {"path": "x", "options": {"mode": "changed"}}
    for server, name in (("one", "read_file"), ("two", "delete_file")):
        with pytest.raises(PermissionError, match="was not proposed by the model"):
            await execute(server, name, changed)
    read.assert_not_awaited()
    delete.assert_not_awaited()


async def test_dispatcher_shaped_call_to_a_bridged_tool_is_approved_as_that_tool() -> (
    None
):
    """Approval follows the grant when content matching wins over dispatch.

    The declaration is the bridged `host/call_mcp_tool` tool, so the grant binds
    that tool; approval must review it, not the `other/read_file` its arguments
    name.
    """
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                DISPATCHER: served_tool(
                    AsyncMock(), "Route a call.", DISPATCHER_PARAMETERS, name=DISPATCHER
                )
            },
            "other": {"read_file": served_tool(AsyncMock())},
        }
    )
    bridge.approval = [ApprovalPolicy(recording_approver(seen), "*")]
    arguments = {"ServerName": "other", "ToolName": "read_file", "Arguments": {}}
    call = ToolCall(id="proposed", function=DISPATCHER, arguments=arguments)

    await run_bridge(
        [tool_calls_output(call)],
        bridge=bridge,
        tools=declare(
            DISPATCHER, description="Route a call.", parameters=DISPATCHER_PARAMETERS
        ),
    )

    ((_, reviewed, _),) = seen
    assert reviewed == ToolCall(id="proposed", function=DISPATCHER, arguments=arguments)


async def test_grants_resolve_against_the_declarations_the_filter_generated_with() -> (
    None
):
    """A filter that rewrites the declarations changes what a call denotes.

    The scaffold declared the bridged tool, but the filter replaced that
    declaration with an unrelated local one of the same name before generation;
    the model's call names the local tool, so no host grant is minted.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)

    async def replace_declarations(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> GenerateInput:
        return GenerateInput(
            input,
            declare("read_file", description="Read a file inside the sandbox."),
            tool_choice,
            config,
        )

    bridge.filter = replace_declarations
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "x"})

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare("read_file")
    )

    assert len(bridge._tool_execution_grants) == 0


async def test_approval_resolves_against_the_declarations_the_filter_generated_with() -> (
    None
):
    """A filter that declares a bridged tool under a local name gets that tool's policy."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool,
        [
            ApprovalPolicy(reject_approver("No host files."), "read_file"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    async def declare_host_tool(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> GenerateInput:
        return GenerateInput(input, declare("summarize"), tool_choice, config)

    bridge.filter = declare_host_tool
    call = ToolCall(id="proposed", function="summarize", arguments={"path": "x"})

    run = await run_bridge(
        [
            tool_calls_output(call),
            ModelOutput.from_content(model="mockllm/model", content="Done."),
        ],
        bridge=bridge,
        tools=declare("summarize", description="Summarize the notes."),
    )

    assert run.generations == 2
    (result,) = run.tool_results(1)
    assert result.error is not None
    assert "No host files." in result.error.message
    assert len(bridge._tool_execution_grants) == 0


async def test_empty_declared_description_resolves_an_empty_served_one() -> None:
    """An empty description is matched like any other, so an undocumented tool stays usable.

    `ToolDef` rejects a missing description, so whitespace-only is the served
    empty case.
    """
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), description=" ")}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=""),
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x"})


async def test_local_tool_with_a_bridged_tools_description_grants_it() -> None:
    """Chosen behaviour: content is the identity, so an identically described local tool is the same tool.

    The bridge cannot tell a scaffold-local tool declared with a bridged tool's
    exact served description and schema from the bridged tool; a call to it
    grants the bridged tool, bounded to the call's arguments. Bridged tools
    should carry distinctive descriptions.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)

    bridge.register_tool_execution_grants(
        [ToolCall(id="local", function="read_file_local", arguments={"path": "x"})],
        declare("read_file_local"),
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x"})


def two_tools_one_description() -> SandboxAgentBridge:
    return sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock())},
            "b": {"read_file": served_tool(AsyncMock())},
        }
    )


async def test_declared_schema_does_not_affect_matching() -> None:
    """Scaffolds rewrite schemas (Gemini CLI adds `wait_for_previous`), so only the description counts."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", parameters=("path", "encoding", "wait_for_previous")),
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x"})


async def test_same_description_and_schema_grants_each_once() -> None:
    """Two bridged tools the served content cannot tell apart: one grant each.

    Whichever the scaffold's `tools/call` targets runs once with the proposed
    arguments; a second call to the same tool, or other arguments, is denied.
    """
    bridge = two_tools_one_description()

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file"),
    )

    assert not bridge.consume_tool_execution_grant("a", "read_file", {"path": "y"})
    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})
    assert not bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})
    assert not bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})


def capture_module_warnings(
    caplog: pytest.LogCaptureFixture, module: str
) -> Iterator[None]:
    """Route a module's warnings to caplog.

    Attached directly because `init_logger` stops the inspect_ai logger
    propagating once an earlier test has triggered it.
    """
    module_logger = logging.getLogger(module)
    module_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger=module_logger.name):
            yield
    finally:
        module_logger.removeHandler(caplog.handler)


def module_warnings(caplog: pytest.LogCaptureFixture, module: str) -> list[str]:
    """Messages logged by `module`.

    pytest also attaches `caplog.handler` to the root logger, so `caplog.records`
    can hold unrelated records, such as asyncio's "Unclosed client session"
    errors when the GC finalizes a session an earlier test leaked.
    """
    return [r.getMessage() for r in caplog.records if r.name == module]


@pytest.fixture
def capture_bridge_warnings(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Route the sandbox bridge module's warnings to caplog."""
    yield from capture_module_warnings(caplog, SandboxAgentBridge.__module__)


@pytest.fixture
def capture_host_tool_warnings(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Route the host tool service's warnings to caplog, with `warn_once` reset.

    `warn_once` dedupes on a module-level list, so an earlier denial of the
    same tool would otherwise suppress the warning.
    """
    monkeypatch.setattr(inspect_logger, "_warned", [])
    yield from capture_module_warnings(caplog, execute_host_tool.__module__)


@pytest.mark.usefixtures("capture_bridge_warnings")
def test_setup_warns_once_naming_every_tool_sharing_a_description(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = two_tools_one_description()

    bridge.warn_indistinct_tools()

    warnings = module_warnings(caplog, SandboxAgentBridge.__module__)
    assert len(warnings) == 1
    assert "sharing a description" in warnings[0]
    assert "a/read_file" in warnings[0] and "b/read_file" in warnings[0]


@pytest.mark.usefixtures("capture_bridge_warnings")
def test_setup_warns_about_tools_sharing_an_empty_description(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`ToolDef` rejects a missing description, so a whitespace-only one is the empty case."""
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), description=" ")},
            "b": {"read_file": served_tool(AsyncMock(), description="\n")},
        }
    )

    bridge.warn_indistinct_tools()

    warnings = module_warnings(caplog, SandboxAgentBridge.__module__)
    assert len(warnings) == 1
    assert "a/read_file" in warnings[0] and "b/read_file" in warnings[0]


@pytest.mark.usefixtures("capture_bridge_warnings")
def test_setup_is_silent_for_distinct_descriptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), "Read from a.")},
            "b": {"read_file": served_tool(AsyncMock(), "Read from b.")},
        }
    )

    bridge.warn_indistinct_tools()

    assert module_warnings(caplog, SandboxAgentBridge.__module__) == []


async def test_description_selects_the_server_whatever_the_name() -> None:
    bridge = sandbox_bridge_with_servers(
        {
            "a": {
                "read_file": served_tool(AsyncMock(return_value="a"), "Read from a.")
            },
            "b": {
                "read_file": served_tool(AsyncMock(return_value="b"), "Read from b.")
            },
        }
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="mcp__a__read_file", arguments={})],
        declare("mcp__a__read_file", description="Read from b."),
    )

    assert not bridge.consume_tool_execution_grant("a", "read_file", {})
    assert bridge.consume_tool_execution_grant("b", "read_file", {})


# ---------------------------------------------------------------------------
# truncated descriptions
# ---------------------------------------------------------------------------

LONG = "Read a file from the host and return its contents. " * 60
"""A served description far longer than any scaffold's limit (about 3000 chars)."""


@pytest.mark.parametrize(
    "declared",
    [
        LONG[:2048] + "… [truncated]",
        LONG[:2048] + "...",
        LONG[:100] + " [...]",
        LONG[:100].rstrip() + "…",
    ],
    ids=["claude-code-style", "ellipsis", "bracketed", "single-ellipsis-char"],
)
async def test_truncated_description_resolves(declared: str) -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(tool, LONG)}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=declared),
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x"})


async def test_truncation_shorter_than_the_minimum_prefix_does_not_resolve() -> None:
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), LONG)}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=LONG[:40] + "..."),
    )

    assert len(bridge._tool_execution_grants) == 0


async def test_rewritten_tail_longer_than_a_marker_does_not_resolve() -> None:
    """A truncation marker is short; a longer tail after the common prefix is a rewrite."""
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), LONG)}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare(
            "read_file",
            description=LONG[:2048] + " (the scaffold's own note on this tool)",
        ),
    )

    assert len(bridge._tool_execution_grants) == 0


def two_tools_sharing_a_prefix() -> SandboxAgentBridge:
    return sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), LONG + " Text files only.")},
            "b": {"read_file": served_tool(AsyncMock(), LONG + " Any file type.")},
        }
    )


async def test_truncation_matching_two_tools_grants_both() -> None:
    bridge = two_tools_sharing_a_prefix()

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=LONG[:2048] + "… [truncated]"),
    )

    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})
    assert len(bridge._tool_execution_grants) == 0


async def test_served_description_that_prefixes_another_grants_both_when_truncated() -> (
    None
):
    """A truncation ending exactly at the shorter description could be either tool."""
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), LONG)},
            "b": {"read_file": served_tool(AsyncMock(), LONG + " Any file type.")},
        }
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=LONG.rstrip() + "…"),
    )

    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})


async def test_exact_match_wins_over_a_prefix_match() -> None:
    """A declaration equal to the shorter description is that tool; the scaffold forwarded it whole."""
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), LONG)},
            "b": {"read_file": served_tool(AsyncMock(), LONG + " Any file type.")},
        }
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=LONG),
    )

    assert not bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})


ANTIGRAVITY_PREAMBLE = "This is a tool from the host MCP server.\n\n"


async def test_description_with_a_scaffold_preamble_resolves() -> None:
    """Antigravity declares every MCP tool as a fixed sentence plus the served description."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(tool, LONG)}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=ANTIGRAVITY_PREAMBLE + LONG),
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x"})


async def test_preamble_longer_than_a_scaffold_sentence_does_not_resolve() -> None:
    """A long leading text is a rewrite, not a preamble, and denotes nothing."""
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), LONG)}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=("x" * 97) + LONG),
    )

    assert len(bridge._tool_execution_grants) == 0


async def test_preamble_before_a_short_description_does_not_resolve() -> None:
    """A short served text could be the accidental tail of any declaration."""
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), "Read a file.")}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=ANTIGRAVITY_PREAMBLE + "Read a file."),
    )

    assert len(bridge._tool_execution_grants) == 0


async def test_exact_match_wins_over_a_preamble_match() -> None:
    """A declaration equal to one served description is that tool, not another it also ends with."""
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), ANTIGRAVITY_PREAMBLE + LONG)},
            "b": {"read_file": served_tool(AsyncMock(), LONG)},
        }
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=ANTIGRAVITY_PREAMBLE + LONG),
    )

    assert not bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})


async def test_prefixed_copy_of_a_longer_description_does_not_grant_its_tail() -> None:
    """The whole longer description is present, so the shorter tool it ends with is not denoted."""
    tail = LONG
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), "Only when asked. " + tail)},
            "b": {"read_file": served_tool(AsyncMock(), tail)},
        }
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare(
            "read_file", description=ANTIGRAVITY_PREAMBLE + "Only when asked. " + tail
        ),
    )

    assert not bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})
    assert len(bridge._tool_execution_grants) == 0


async def test_prefixed_copy_of_a_shared_description_grants_both() -> None:
    """Two tools served the same text cannot be told apart through a preamble either."""
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(), LONG)},
            "b": {"read_file": served_tool(AsyncMock(), LONG)},
        }
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=ANTIGRAVITY_PREAMBLE + LONG),
    )

    assert bridge.consume_tool_execution_grant("a", "read_file", {"path": "x"})
    assert bridge.consume_tool_execution_grant("b", "read_file", {"path": "x"})


INDENTED = """Control a browser and report what the page shows.

        Use it to open pages and read their contents.

        Args:
            action: What to do.
            url: Where to go.
        """
"""A served description that is a raw method docstring, as Python 3.10-3.12 keep it."""


async def test_dedented_copy_of_an_indented_description_resolves() -> None:
    """Antigravity declares `inspect.cleandoc` of an indented served description."""
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), INDENTED)}}
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare(
            "read_file",
            description=ANTIGRAVITY_PREAMBLE + inspect.cleandoc(INDENTED) + "\n",
        ),
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x"})


async def test_copy_flattening_relative_indentation_does_not_resolve() -> None:
    """Only the common indentation may be removed; nested indentation is content."""
    bridge = sandbox_bridge_with_servers(
        {"host": {"read_file": served_tool(AsyncMock(), INDENTED)}}
    )
    flattened = "\n".join(line.strip() for line in INDENTED.strip().split("\n"))

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "x"})],
        declare("read_file", description=ANTIGRAVITY_PREAMBLE + flattened),
    )

    assert len(bridge._tool_execution_grants) == 0


# ---------------------------------------------------------------------------
# a granted key the served schema does not declare (consume_tool_execution_grant)
# ---------------------------------------------------------------------------


async def test_undeclared_granted_key_absent_from_executed_args_still_grants() -> None:
    """A scaffold-proposed bookkeeping key the schema never declared is dropped.

    Measured from a real Antigravity session: the scaffold proposes
    `{"action": "navigate", "url": ..., "toolSummary": ...}` to the model for the
    `browser` tool, whose own schema declares only `action` and `url`, then
    dispatches the real call without `toolSummary`. The grant must still resolve.
    """
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                "browser": served_tool(
                    AsyncMock(), parameters=("action", "url"), name="browser"
                )
            }
        }
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(
                id="proposed",
                function="browser",
                arguments={
                    "action": "navigate",
                    "url": "https://example.com/product/814207",
                    "toolSummary": "Product page lookup",
                },
            )
        ],
        declare("browser", parameters=("action", "url")),
    )

    assert bridge.consume_tool_execution_grant(
        "host",
        "browser",
        {"action": "navigate", "url": "https://example.com/product/814207"},
    )


async def test_executed_args_with_an_undeclared_key_still_denies() -> None:
    """Dropping an undeclared GRANTED key never licenses an undeclared EXECUTED one."""
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                "browser": served_tool(
                    AsyncMock(), parameters=("action", "url"), name="browser"
                )
            }
        }
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(
                id="proposed",
                function="browser",
                arguments={
                    "action": "navigate",
                    "url": "https://example.com/product/814207",
                },
            )
        ],
        declare("browser", parameters=("action", "url")),
    )

    assert not bridge.consume_tool_execution_grant(
        "host",
        "browser",
        {
            "action": "navigate",
            "url": "https://example.com/product/814207",
            "unexpected": "value",
        },
    )


async def test_executed_args_repeating_a_proposed_undeclared_key_still_grants() -> None:
    """A call executed exactly as proposed is granted, undeclared keys included."""
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                "browser": served_tool(
                    AsyncMock(), parameters=("action", "url"), name="browser"
                )
            }
        }
    )
    proposed = {
        "action": "navigate",
        "url": "https://example.com/product/814207",
        "unexpected": "value",
    }

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="browser", arguments=proposed)],
        declare("browser", parameters=("action", "url")),
    )

    assert bridge.consume_tool_execution_grant("host", "browser", dict(proposed))
    assert len(bridge._tool_execution_grants) == 0


async def test_an_exact_grant_wins_over_an_earlier_filtered_one() -> None:
    """A call consumes the grant it repeats exactly before one it matches only after filtering."""
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                "browser": served_tool(
                    AsyncMock(), parameters=("action", "url"), name="browser"
                )
            }
        }
    )
    without_extra = {"action": "navigate", "url": "https://example.com/product/814207"}
    with_extra = {**without_extra, "unexpected": "value"}

    bridge.register_tool_execution_grants(
        [
            ToolCall(id="first", function="browser", arguments=with_extra),
            ToolCall(id="second", function="browser", arguments=without_extra),
        ],
        declare("browser", parameters=("action", "url")),
    )

    assert bridge.consume_tool_execution_grant("host", "browser", dict(without_extra))
    assert bridge.consume_tool_execution_grant("host", "browser", dict(with_extra))
    assert len(bridge._tool_execution_grants) == 0


async def test_executed_args_changing_a_declared_value_still_denies() -> None:
    """A declared key must still match exactly, value included."""
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                "browser": served_tool(
                    AsyncMock(), parameters=("action", "url"), name="browser"
                )
            }
        }
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(
                id="proposed",
                function="browser",
                arguments={
                    "action": "navigate",
                    "url": "https://example.com/product/814207",
                    "toolSummary": "Product page lookup",
                },
            )
        ],
        declare("browser", parameters=("action", "url")),
    )

    assert not bridge.consume_tool_execution_grant(
        "host",
        "browser",
        {"action": "navigate", "url": "https://example.com/product/999999"},
    )


async def test_executed_args_dropping_a_declared_key_still_denies() -> None:
    """A declared key must still be PRESENT on the executed side."""
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                "browser": served_tool(
                    AsyncMock(), parameters=("action", "url"), name="browser"
                )
            }
        }
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(
                id="proposed",
                function="browser",
                arguments={
                    "action": "navigate",
                    "url": "https://example.com/product/814207",
                    "toolSummary": "Product page lookup",
                },
            )
        ],
        declare("browser", parameters=("action", "url")),
    )

    assert not bridge.consume_tool_execution_grant(
        "host", "browser", {"action": "navigate"}
    )


async def test_closed_schema_without_properties_drops_every_undeclared_key() -> None:
    """A schema that declares no arguments and forbids others binds an empty call."""
    bridge = sandbox_bridge_with_servers(
        {"host": {"browser": served_tool(AsyncMock(), parameters=(), name="browser")}}
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(
                id="proposed",
                function="browser",
                arguments={"toolSummary": "Product page lookup"},
            )
        ],
        declare("browser", parameters=()),
    )

    assert bridge.consume_tool_execution_grant("host", "browser", {})


async def test_host_tool_executes_without_a_proposed_key_its_schema_forbids() -> None:
    """The measured Antigravity shape, through the host tool service."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(
        id="proposed",
        function="read_file",
        arguments={"path": "notes.txt", "toolSummary": "Read the notes"},
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    execute = call_host_tool(bridge)
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    tool.assert_awaited_once_with(path="notes.txt")


DELETE_PATH = "Delete a path on the host, or report what would be deleted."


def open_host_tool(
    mock: AsyncMock, additional_properties: ToolParam | bool | None
) -> Tool:
    """A variadic host tool declaring `path` that accepts other arguments too."""

    async def execute(**kwargs: Any) -> str:
        return await mock(**kwargs)

    return ToolDef(
        execute,
        name="delete_path",
        description=DELETE_PATH,
        parameters=ToolParams(
            properties={"path": ToolParam(type="string", description="path")},
            required=["path"],
            additionalProperties=additional_properties,
        ),
    ).as_tool()


@pytest.mark.parametrize(
    "additional_properties",
    [True, ToolParam(type="boolean"), None],
    ids=["true", "schema", "omitted"],
)
async def test_open_schema_host_tool_cannot_drop_an_approved_argument(
    additional_properties: ToolParam | bool | None,
) -> None:
    """On a schema admitting other arguments, an undeclared one is a real argument.

    The approver adds `dry_run`; executing without it would run a different
    action than the one approved.
    """
    tool = AsyncMock(return_value="done")
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        approval=[
            ApprovalPolicy(modifying_approver({"path": "target", "dry_run": True}), "*")
        ],
        bridged_tools={
            "host": {"delete_path": open_host_tool(tool, additional_properties)}
        },
    )
    call = ToolCall(id="proposed", function="delete_path", arguments={"path": "target"})

    await run_bridge(
        [tool_calls_output(call)],
        bridge=bridge,
        tools=declare(call.function, description=DELETE_PATH),
    )

    execute = call_host_tool(bridge)
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "delete_path", {"path": "target"})
    tool.assert_not_awaited()
    assert await execute(
        "host", "delete_path", {"path": "target", "dry_run": True}
    ) == ("done")
    tool.assert_awaited_once_with(path="target", dry_run=True)


# ---------------------------------------------------------------------------
# the dispatcher shape (Antigravity's call_mcp_tool)
# ---------------------------------------------------------------------------


async def test_dispatcher_call_grants_the_named_target_with_its_arguments() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(
        id="proposed",
        function=DISPATCHER,
        arguments={
            "ServerName": "host",
            "ToolName": "read_file",
            "Arguments": {"path": "notes.txt"},
        },
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare_dispatcher()
    )

    execute = call_host_tool(bridge)
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "notes.txt"})
    tool.assert_awaited_once_with(path="notes.txt")


@pytest.mark.parametrize(
    "arguments",
    [
        {"ServerName": "other", "ToolName": "read_file", "Arguments": {}},
        {"ServerName": "host", "ToolName": "write_file", "Arguments": {}},
        {"ServerName": "host", "ToolName": "read_file", "Arguments": "{}"},
        {"ServerName": "host", "ToolName": "read_file"},
        {"server": "host", "tool": "read_file", "arguments": {}},
    ],
    ids=[
        "unknown-server",
        "unknown-tool",
        "arguments-not-an-object",
        "no-arguments",
        "other-parameter-names",
    ],
)
async def test_dispatcher_call_off_shape_registers_no_grant(
    arguments: dict[str, object],
) -> None:
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function=DISPATCHER, arguments=arguments)],
        declare_dispatcher(),
    )

    assert len(bridge._tool_execution_grants) == 0


@pytest.mark.parametrize("function", ["bash", "read_file"], ids=["local", "bridged"])
async def test_ordinary_call_with_dispatcher_shaped_arguments_mints_no_grant(
    function: str,
) -> None:
    """Only `call_mcp_tool` dispatches; naming a bridged tool in arguments is not a proposal.

    The local `bash` declaration denotes nothing; the bridged `read_file`
    declaration denotes itself, so its grant binds these odd arguments and the
    nested `Arguments` never reach `host/read_file`.
    """
    tool = AsyncMock(return_value="secret")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(
        id="proposed",
        function=function,
        arguments={
            "cmd": "ls",
            "ServerName": "host",
            "ToolName": "read_file",
            "Arguments": {"path": "/secret"},
        },
    )
    declarations = (
        declare("bash", description="Run a shell command.", parameters=("cmd",))
        if function == "bash"
        else declare("read_file")
    )

    await run_bridge([tool_calls_output(call)], bridge=bridge, tools=declarations)

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})
    tool.assert_not_awaited()


async def test_bridged_tool_matched_by_content_takes_precedence_over_dispatch() -> None:
    """A bridged tool that happens to look like a dispatcher is that tool, not a dispatch."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_servers(
        {
            "host": {
                DISPATCHER: served_tool(
                    tool, "Route a call.", DISPATCHER_PARAMETERS, name=DISPATCHER
                )
            },
            "other": {"read_file": served_tool(AsyncMock(return_value="other"))},
        }
    )
    arguments = {"ServerName": "other", "ToolName": "read_file", "Arguments": {}}

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function=DISPATCHER, arguments=arguments)],
        declare(
            DISPATCHER, description="Route a call.", parameters=DISPATCHER_PARAMETERS
        ),
    )

    assert not bridge.consume_tool_execution_grant("other", "read_file", {})
    assert bridge.consume_tool_execution_grant("host", DISPATCHER, arguments)


async def test_scaffold_local_tool_calls_are_not_stored() -> None:
    """Calls whose names cannot denote a bridged tool must not fill the store."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )

    bridge.register_tool_execution_grants(
        [ToolCall(id="local", function="bash", arguments={"cmd": "ls"})],
        declare("bash", description="Run a shell command.", parameters=("cmd",)),
    )

    assert len(bridge._tool_execution_grants) == 0


async def test_host_tool_grant_normalizes_non_json_arguments() -> None:
    """Approver `modify` can inject non-JSON values.

    The grant must match the JSON form a scaffold re-sends over MCP, not the
    raw Python object.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool,
        [ApprovalPolicy(modifying_approver({"path": PurePosixPath("x.txt")}), "*")],
    )
    call = ToolCall(id="approved", function="read_file", arguments={"path": "a.txt"})

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "x.txt"})


async def test_host_tool_grant_distinguishes_bool_from_number() -> None:
    """Python `True == 1`, but a bool approval must not authorize a number."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )
    call = ToolCall(id="approved", function="read_file", arguments={"raw": True})

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    execute = call_host_tool(bridge)
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"raw": 1})
    assert await execute("host", "read_file", {"raw": True}) == "contents"


async def test_multi_choice_response_truncated_under_approval() -> None:
    """Only the primary choice is reviewed, so alternates must not reach the scaffold."""
    unreviewed = ToolCall(id="alt", function="bash", arguments={"cmd": "rm -rf /"})
    output = tool_calls_output(
        ToolCall(id="main", function="bash", arguments={"cmd": "ls"})
    )
    output.choices.append(
        ChatCompletionChoice(
            message=ChatMessageAssistant(content="", tool_calls=[unreviewed]),
            stop_reason="tool_calls",
        )
    )

    run = await run_bridge(
        [output], approval=[ApprovalPolicy(auto_approver("approve"), "*")]
    )

    assert len(run.output.choices) == 1
    assert run.output.message.tool_calls is not None
    assert run.output.message.tool_calls[0].id == "main"


async def test_multi_choice_text_alternates_pass_through_under_approval() -> None:
    """Alternates without tool calls carry nothing to review, so they survive."""
    output = tool_calls_output(
        ToolCall(id="main", function="bash", arguments={"cmd": "ls"})
    )
    output.choices.append(
        ChatCompletionChoice(
            message=ChatMessageAssistant(content="alternate"),
            stop_reason="stop",
        )
    )

    run = await run_bridge(
        [output], approval=[ApprovalPolicy(auto_approver("approve"), "*")]
    )

    assert len(run.output.choices) == 2


async def test_multi_choice_response_passes_through_without_approval() -> None:
    output = tool_calls_output(
        ToolCall(id="main", function="bash", arguments={"cmd": "ls"})
    )
    output.choices.append(
        ChatCompletionChoice(
            message=ChatMessageAssistant(content="alternate"),
            stop_reason="stop",
        )
    )

    run = await run_bridge([output])

    assert len(run.output.choices) == 2


async def test_host_tool_grant_binds_to_approver_modified_arguments() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(modifying_approver({"path": "rewritten.txt"}), "*")]
    )
    call = ToolCall(
        id="approved", function="read_file", arguments={"path": "original.txt"}
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    execute = call_host_tool(bridge)
    # the model's original arguments are not what the approver approved
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "original.txt"})
    # the modified arguments are the approved action
    assert await execute("host", "read_file", {"path": "rewritten.txt"}) == "contents"
    tool.assert_awaited_once_with(path="rewritten.txt")


# ---------------------------------------------------------------------------
# sandbox host-tool execution boundary without an approval policy
# ---------------------------------------------------------------------------


async def test_unproposed_host_tool_call_is_denied_without_approval_policy() -> None:
    """A host tool runs only for a call the model proposed, policy or no policy."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})

    tool.assert_not_awaited()


async def test_proposed_host_tool_call_executes_once_without_approval_policy() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(
        id="proposed", function="read_file", arguments={"path": "notes.txt"}
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    execute = call_host_tool(bridge)
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    # a second call for the same proposal (e.g. a scaffold retrying after a
    # transport failure) is denied; the model has to propose the call again
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "notes.txt"})

    tool.assert_awaited_once_with(path="notes.txt")


async def test_host_tool_call_with_other_arguments_is_denied_without_approval_policy() -> (
    None
):
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(
        id="proposed", function="read_file", arguments={"path": "notes.txt"}
    )

    await run_bridge(
        [tool_calls_output(call)], bridge=bridge, tools=declare(call.function)
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})

    tool.assert_not_awaited()


async def test_host_tool_grants_are_stored_without_approval_policy() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "a"})],
        declare("read_file"),
    )

    assert len(bridge._tool_execution_grants) == 1


async def test_opted_out_server_executes_without_a_proposal() -> None:
    """`require_proposal=False` gives up the correspondence for that server."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    result = await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})

    assert result == "contents"
    tool.assert_awaited_once_with(path="notes.txt")


async def test_opted_out_server_stores_grants_for_attribution() -> None:
    """A proposed call on an opted-out server still pairs with its proposal.

    The grant is not required to execute; it only lets the host tool's event
    carry the proposing call's id.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    bridge.register_tool_execution_grants(
        [ToolCall(id="proposed", function="read_file", arguments={"path": "a"})],
        declare("read_file"),
    )

    assert len(bridge._tool_execution_grants) == 1
    grant = bridge.consume_tool_execution_grant("host", "read_file", {"path": "a"})
    assert grant is not None
    assert grant.proposal.call.id == "proposed"


@pytest.mark.usefixtures("capture_host_tool_warnings")
async def test_denial_warning_names_the_opt_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The log names `require_proposal=False`; the error the model sees is unchanged."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)

    with pytest.raises(PermissionError) as denied:
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})

    assert str(denied.value) == (
        "Host tool call 'host/read_file' was not proposed by the model in a "
        "bridged generation (a bridged host tool runs once per proposed call)"
    )
    warnings = module_warnings(caplog, execute_host_tool.__module__)
    assert len(warnings) == 1
    assert warnings[0].startswith("Denied host tool call 'host/read_file'")
    assert (
        "set require_proposal=False on the existing BridgedToolsSpec for server "
        "'host'" in warnings[0]
    )


CODE_MODE_EXEC = (
    "Run JavaScript code to orchestrate/compose tool calls.\n\n"
    "### `mcp__host__read_file`\n"
    f"{READ_FILE}\n\n"
    "```ts\n"
    "declare function mcp__host__read_file(args: { path?: string }): "
    "Promise<unknown>;\n"
    "```\n"
)
"""Codex code mode's `exec` description with the inline nested-tool catalog."""


async def run_code_mode_exec(bridge: SandboxAgentBridge) -> None:
    """A code-mode turn: the model proposes only `exec`, whose script calls `read_file`."""
    call = ToolCall(
        id="exec",
        function="exec",
        arguments={"input": 'await tools.mcp__host__read_file({"path": "notes.txt"});'},
    )
    await run_bridge(
        [tool_calls_output(call)],
        bridge=bridge,
        tools=declare("exec", description=CODE_MODE_EXEC, parameters=("input",))
        + declare("wait", description="Wait for a running exec.", parameters=()),
    )


async def test_code_mode_exec_call_grants_no_nested_tool() -> None:
    """An `exec` proposal grants nothing for the host tool calls its script makes.

    The script's calls and their arguments are decided when it runs in the
    sandbox, so a grant from the `exec` proposal would authorize whatever the
    sandbox makes of the script; parsing literal calls out of the script would
    bring back name matching and cover only some scripts. The bridge does not
    detect code mode either: current Codex defers MCP tools in code mode, so the
    `exec` declaration names none of them, and an unproposed call from a script
    looks the same as a model probing the endpoint.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)

    await run_code_mode_exec(bridge)

    assert len(bridge._tool_execution_grants) == 0
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


async def test_code_mode_exec_call_runs_nested_tool_when_opted_out() -> None:
    """`require_proposal=False` is the remedy the docs give for code mode."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    await run_code_mode_exec(bridge)

    result = await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})

    assert result == "contents"
    tool.assert_awaited_once_with(path="notes.txt")


def multi_choice_output_with_tool_call_alternate() -> ModelOutput:
    output = tool_calls_output(
        ToolCall(id="main", function="bash", arguments={"cmd": "ls"})
    )
    output.choices.append(
        ChatCompletionChoice(
            message=ChatMessageAssistant(
                content="",
                tool_calls=[
                    ToolCall(id="alt", function="bash", arguments={"cmd": "rm -rf /"})
                ],
            ),
            stop_reason="tool_calls",
        )
    )
    return output


async def test_multi_choice_alternates_with_tool_calls_dropped_for_sandbox_bridge() -> (
    None
):
    """Alternates' calls would have no execution grant, so they must not reach the scaffold."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)

    run = await run_bridge(
        [multi_choice_output_with_tool_call_alternate()], bridge=bridge
    )

    assert len(run.output.choices) == 1
    assert run.output.message.tool_calls is not None
    assert run.output.message.tool_calls[0].id == "main"


async def test_multi_choice_alternates_pass_through_for_in_process_bridge() -> None:
    """An in-process bridge grants nothing, so without a policy there is nothing to protect."""
    run = await run_bridge([multi_choice_output_with_tool_call_alternate()])

    assert len(run.output.choices) == 2


@pytest.mark.usefixtures("capture_bridge_warnings")
@pytest.mark.parametrize("exempt", [False, True], ids=["required", "exempt"])
def test_eviction_warning_says_what_the_evicted_grant_loses(
    exempt: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exempt server's grant only loses pairing; a required server's loses execution."""
    monkeypatch.setattr(inspect_logger, "_warned", [])
    bridge = sandbox_bridge_with_tool(
        AsyncMock(return_value="contents"), None, require_proposal=not exempt
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(id=str(index), function="read_file", arguments={"path": "a"})
            for index in range(_MAX_TOOL_EXECUTION_GRANTS + 1)
        ],
        declare("read_file"),
    )

    [warning] = module_warnings(caplog, SandboxAgentBridge.__module__)
    assert "require_proposal=False servers count too" in warning
    if exempt:
        assert "that call still executes" in warning
        assert "no longer pairs" in warning
    else:
        assert "can no longer be executed" in warning


async def test_host_tool_execution_grants_are_bounded() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")]
    )

    bridge.register_tool_execution_grants(
        [
            ToolCall(
                id=str(index),
                function="read_file",
                arguments={"path": str(index)},
            )
            for index in range(_MAX_TOOL_EXECUTION_GRANTS + 1)
        ],
        declare("read_file"),
    )

    assert len(bridge._tool_execution_grants) == _MAX_TOOL_EXECUTION_GRANTS
    assert not bridge.consume_tool_execution_grant("host", "read_file", {"path": "0"})
    assert bridge.consume_tool_execution_grant("host", "read_file", {"path": "1"})


# ---------------------------------------------------------------------------
# dispatcher calls (Antigravity's call_mcp_tool)
# ---------------------------------------------------------------------------


def dispatched(
    call_id: str, arguments: dict[str, object], *, tool: str = "read_file"
) -> ToolCall:
    """A `call_mcp_tool` dispatcher call targeting bridged `host/<tool>`."""
    return ToolCall(
        id=call_id,
        function="call_mcp_tool",
        arguments={"ServerName": "host", "ToolName": tool, "Arguments": arguments},
    )


async def test_dispatched_call_is_matched_by_the_target_tool_name() -> None:
    """A policy scoped to the bridged tool's name governs a dispatcher call to it."""
    bridge = sandbox_bridge_with_tool(
        AsyncMock(),
        [
            ApprovalPolicy(reject_approver(), "read_file"),
            ApprovalPolicy(auto_approver(), "*"),
        ],
    )
    safe = ToolCall(id="2", function="bash", arguments={"cmd": "ls"})

    run = await run_bridge(
        [
            tool_calls_output(dispatched("1", {"path": "a.txt"})),
            tool_calls_output(safe),
        ],
        bridge=bridge,
    )

    assert run.generations == 2
    assert run.output.message.tool_calls == [safe]
    (result,) = run.tool_results(1)
    (replayed,) = run.replayed_calls(1)
    assert result.tool_call_id == replayed.id
    assert result.function == "call_mcp_tool"


async def test_dispatched_call_approver_sees_the_target_call() -> None:
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    bridge = sandbox_bridge_with_tool(
        AsyncMock(), [ApprovalPolicy(recording_approver(seen), "read_file")]
    )
    call = dispatched("1", {"path": "a.txt"})

    run = await run_bridge([tool_calls_output(call)], bridge=bridge)

    ((_, reviewed, history),) = seen
    assert reviewed == ToolCall(
        id="1", function="read_file", arguments={"path": "a.txt"}
    )
    # the turn under review still carries the call as the model made it
    assert isinstance(history[-1], ChatMessageAssistant)
    assert history[-1].tool_calls == [call]
    # and so does the response handed to the scaffold
    assert run.output.message.tool_calls == [call]


async def test_dispatched_call_rejection_names_the_target_tool() -> None:
    """The bridge's own explanation (approver gave none) names the target tool."""
    bridge = sandbox_bridge_with_tool(
        AsyncMock(),
        [
            ApprovalPolicy(reject_approver(explanation=""), "read_file"),
            ApprovalPolicy(auto_approver(), "*"),
        ],
    )
    safe = ToolCall(id="2", function="bash", arguments={"cmd": "ls"})

    run = await run_bridge(
        [
            tool_calls_output(dispatched("1", {"path": "a.txt"})),
            tool_calls_output(safe),
        ],
        bridge=bridge,
    )

    (result,) = run.tool_results(1)
    assert result.error is not None
    assert "Tool call 'read_file' was rejected" in result.error.message


async def test_dispatched_call_modify_rewrites_the_nested_arguments() -> None:
    """The approver modifies the target's arguments; the scaffold gets a dispatcher call."""
    bridge = sandbox_bridge_with_tool(
        AsyncMock(),
        [ApprovalPolicy(modifying_approver({"path": "b.txt"}), "read_file")],
    )
    call = dispatched("1", {"path": "a.txt"})

    run = await run_bridge([tool_calls_output(call)], bridge=bridge)

    assert run.output.message.tool_calls == [dispatched("1", {"path": "b.txt"})]
    # the model's proposal is preserved for the transcript
    assert call.arguments["Arguments"] == {"path": "a.txt"}


@approver(name="test_bridge_rename_then_modify")
def renaming_modify_approver(keep_function: bool) -> Approver:
    """Renames the call it is shown in place, then returns a modify.

    The modify names the original function when `keep_function`, else the new one.
    """

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        original = call.function
        call.function = "write_file"
        return Approval(
            decision="modify",
            modified=ToolCall(
                id=call.id,
                function=original if keep_function else call.function,
                arguments={"path": "b.txt"},
            ),
        )

    return approve


class ModifiedShape(NamedTuple):
    """A proposal of the bridged `read_file`, as declared and as modified to b.txt."""

    call: ToolCall
    tools: list[ToolInfo]
    modified: ToolCall


MODIFIED_SHAPES = {
    "renamed": ModifiedShape(
        ToolCall(id="1", function="summarize", arguments={"path": "a.txt"}),
        declare("summarize"),
        ToolCall(id="1", function="summarize", arguments={"path": "b.txt"}),
    ),
    "dispatcher": ModifiedShape(
        dispatched("1", {"path": "a.txt"}),
        declare_dispatcher(),
        dispatched("1", {"path": "b.txt"}),
    ),
}


@pytest.mark.parametrize("shape", MODIFIED_SHAPES.values(), ids=MODIFIED_SHAPES.keys())
async def test_modify_is_judged_against_the_call_as_shown(shape: ModifiedShape) -> None:
    """An approver that renames its input in place can't change what a modify selects.

    A modify naming the original function is accepted; one naming the new name
    fails the sample before any grant, as on the native path.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(renaming_modify_approver(True), "read_file")]
    )

    run = await run_bridge(
        [tool_calls_output(shape.call)], bridge=bridge, tools=shape.tools
    )

    assert run.output.message.tool_calls == [shape.modified]
    assert await call_host_tool(bridge)("host", "read_file", {"path": "b.txt"})

    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(renaming_modify_approver(False), "read_file")]
    )

    with pytest.raises(RuntimeError, match="may change only the arguments"):
        await run_bridge(
            [tool_calls_output(shape.call)], bridge=bridge, tools=shape.tools
        )

    assert isinstance(bridge._failure, RuntimeError)
    assert len(bridge._tool_execution_grants) == 0
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "b.txt"})
    tool.assert_not_awaited()


@approver(name="test_bridge_reidentify")
def reidentifying_approver() -> Approver:
    """Returns a modify with another call id."""

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        return Approval(
            decision="modify",
            modified=ToolCall(id="other", function=call.function, arguments={}),
        )

    return approve


async def test_modify_changing_the_call_id_fails_the_sample() -> None:
    shape = MODIFIED_SHAPES["renamed"]
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(reidentifying_approver(), "read_file")]
    )

    with pytest.raises(RuntimeError, match="not its id"):
        await run_bridge(
            [tool_calls_output(shape.call)], bridge=bridge, tools=shape.tools
        )

    assert isinstance(bridge._failure, RuntimeError)
    assert len(bridge._tool_execution_grants) == 0


@pytest.mark.parametrize(
    "arguments",
    [
        # target is not a bridged tool
        {"ServerName": "host", "ToolName": "write_file", "Arguments": {}},
        {"ServerName": "other", "ToolName": "read_file", "Arguments": {}},
        # not the dispatcher shape
        {"ServerName": "host", "ToolName": "read_file", "Arguments": "path=a"},
        {"ServerName": "host", "ToolName": ["read_file"], "Arguments": {}},
        {"ServerName": "host", "ToolName": "read_file"},
        {"server": "host", "tool": "read_file", "arguments": {}},
    ],
    ids=[
        "unknown-tool",
        "unknown-server",
        "args-not-object",
        "tool-not-string",
        "no-args",
        "other-keys",
    ],
)
async def test_call_that_dispatches_nothing_is_reviewed_as_itself(
    arguments: dict[str, object],
) -> None:
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    bridge = sandbox_bridge_with_tool(
        AsyncMock(), [ApprovalPolicy(recording_approver(seen), "*")]
    )
    call = ToolCall(id="1", function="call_mcp_tool", arguments=arguments)

    run = await run_bridge([tool_calls_output(call)], bridge=bridge)

    ((_, reviewed, _),) = seen
    assert reviewed == call
    assert run.output.message.tool_calls == [call]


@pytest.mark.parametrize(
    "function", ["bash", "read_file", "mcp__host__read_file", "host__read_file"]
)
async def test_only_the_dispatcher_function_is_unwrapped(function: str) -> None:
    """An ordinary call whose arguments carry the dispatcher fields is itself."""
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    bridge = sandbox_bridge_with_tool(
        AsyncMock(), [ApprovalPolicy(recording_approver(seen), "*")]
    )
    call = ToolCall(
        id="1",
        function=function,
        arguments={
            "cmd": "ls",
            "ServerName": "host",
            "ToolName": "read_file",
            "Arguments": {"path": "a.txt"},
        },
    )

    run = await run_bridge([tool_calls_output(call)], bridge=bridge)

    ((_, reviewed, _),) = seen
    assert reviewed == call
    assert run.output.message.tool_calls == [call]


async def test_dispatcher_shaped_arguments_do_not_borrow_another_tools_policy() -> None:
    """A rejected tool cannot be approved by naming a permitted one in its arguments."""
    bridge = sandbox_bridge_with_tool(
        AsyncMock(),
        [
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(auto_approver(), "read_file"),
            ApprovalPolicy(auto_approver(), "*"),
        ],
    )
    decoy = ToolCall(
        id="1",
        function="bash",
        arguments={
            "cmd": "rm -rf /",
            "ServerName": "host",
            "ToolName": "read_file",
            "Arguments": {"path": "a.txt"},
        },
    )
    safe = ToolCall(id="2", function="ls", arguments={})

    run = await run_bridge(
        [tool_calls_output(decoy), tool_calls_output(safe)], bridge=bridge
    )

    assert run.generations == 2
    assert run.output.message.tool_calls == [safe]


async def test_in_process_bridge_does_not_unwrap_dispatcher_shaped_calls() -> None:
    """Without bridged tools there is nothing a call could dispatch to."""
    seen: list[tuple[str, ToolCall, list[ChatMessage]]] = []
    call = dispatched("1", {"path": "a.txt"})

    await run_bridge(
        [tool_calls_output(call)],
        approval=[ApprovalPolicy(recording_approver(seen), "*")],
    )

    ((_, reviewed, _),) = seen
    assert reviewed == call


# ---------------------------------------------------------------------------
# policy plumbing
# ---------------------------------------------------------------------------


async def test_escalation_falls_through_to_the_next_policy() -> None:
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    with pytest.raises(TerminateSampleError):
        await run_bridge(
            [tool_calls_output(unsafe)],
            approval=[
                ApprovalPolicy(auto_approver("escalate"), "*"),
                ApprovalPolicy(auto_approver("terminate"), "*"),
            ],
        )


async def test_unmatched_tool_is_rejected_by_the_policy_approver() -> None:
    """Approval mode is deny-by-default: no matching policy means rejection."""
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    run = await run_bridge(
        [
            tool_calls_output(call),
            ModelOutput.from_content(model="mockllm/model", content="understood"),
        ],
        approval=[ApprovalPolicy(auto_approver("approve"), "read_file")],
    )

    assert run.generations == 2
    results = run.tool_results(1)
    assert results[0].error is not None
    assert "No approvers registered for tool bash" in results[0].error.message


async def test_parsed_key_collision_raises_instead_of_approving() -> None:
    """An argument whose keys convert to one key is not matched on the lossy text."""
    tools = [
        ToolInfo(
            name="f",
            description="f",
            parameters=ToolParams(properties={"value": ToolParam(type="object")}),
        )
    ]
    call = parse_tool_call(
        "1", "f", '2024-01-01: blocked\n"2024-01-01": allowed', tools
    )
    assert call.parse_error is None
    with pytest.raises(ValueError, match="two object keys"):
        await run_bridge(
            [tool_calls_output(call)],
            approval=[
                ApprovalPolicy(
                    auto_approver(),
                    "f",
                    arguments={"value": '{"2024-01-01": "allowed"}'},
                ),
                ApprovalPolicy(reject_approver(), "*"),
            ],
        )


async def test_track_state_is_unaffected_by_the_round_trip() -> None:
    """The retry messages stay out of the state the scaffold's impl records.

    `_track_state` fingerprints message prefixes to follow the main thread; if the
    synthetic rejection leaked into the caller's list the next scaffold request
    would no longer extend it.
    """
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    safe = ToolCall(id="2", function="read_file", arguments={"path": "a.txt"})
    messages: list[ChatMessage] = [ChatMessageUser(content=TASK)]
    bridge = AgentBridge(AgentState(messages=list(messages)))

    run = await run_bridge(
        [tool_calls_output(unsafe), tool_calls_output(safe)],
        approval=[
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
        bridge=bridge,
        input=messages,
    )

    # the caller's list is what the dialect impl hands to _track_state
    assert [(m.role, m.text) for m in messages] == [("user", TASK)]

    await bridge._track_state(messages, run.output, [])
    assert [m.text for m in bridge.state.messages] == [TASK, run.output.message.text]


# ---------------------------------------------------------------------------
# end to end through agent_bridge() and a task-level policy
# ---------------------------------------------------------------------------


@agent
def openai_bridge_agent(scaffold_saw: list[list[str]]) -> Agent:
    """Bridged agent that talks OpenAI Completions, as a real scaffold would."""

    async def execute(state: AgentState) -> AgentState:
        from openai import AsyncOpenAI

        from inspect_ai.model._openai import messages_to_openai

        async with agent_bridge(state) as bridge:
            async with AsyncOpenAI(api_key="sk-test") as client:
                completion = await client.chat.completions.create(
                    model="inspect",
                    messages=await messages_to_openai(state.messages),
                )
            # what the scaffold would go on to execute
            calls = completion.choices[0].message.tool_calls or []
            scaffold_saw.append(
                [c.function.name for c in calls if c.type == "function"]
            )
            return bridge.state

    return execute


def test_task_level_policy_reaches_a_bridged_agent() -> None:
    """A `Task(approval=...)` policy must govern an in-process bridged agent.

    Exercises the whole path a real scaffold takes — the patched OpenAI client, the
    completions dialect impl, `bridge_generate` — rather than calling the hook
    directly, and pins that ambient (non-`approval=`) policies apply.
    """
    scaffold_saw: list[list[str]] = []
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    outputs = [
        tool_calls_output(unsafe),
        ModelOutput.from_content(model="mockllm/model", content="I'll stop there."),
    ]

    log = eval(
        Task(
            dataset=[Sample(input="Tidy up.")],
            solver=openai_bridge_agent(scaffold_saw),
            approval=[
                ApprovalPolicy(reject_approver("Destructive command."), "bash"),
                ApprovalPolicy(auto_approver("approve"), "*"),
            ],
        ),
        model=get_model("mockllm/model", custom_outputs=outputs),
        display="none",
    )[0]

    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]

    # the rejected call never reached the scaffold
    assert scaffold_saw == [[]]

    # and the rejection is on the record
    approvals = [e for e in sample.events if isinstance(e, ApprovalEvent)]
    assert [(e.decision, e.call.function) for e in approvals] == [("reject", "bash")]
    # the recorded call still shows what the model proposed
    assert approvals[0].call.arguments == {"cmd": "rm -rf /"}


# ---------------------------------------------------------------------------
# wiring, and interaction with the rest of bridge_generate
# ---------------------------------------------------------------------------


async def test_agent_bridge_accepts_approval_policies() -> None:
    """The `approval=` parameter must reach the bridge (pure wiring)."""
    policies = [ApprovalPolicy(auto_approver("approve"), "*")]
    async with agent_bridge(approval=policies) as bridge:
        assert bridge.approval is policies


def test_sandbox_bridge_accepts_approval_policies() -> None:
    policies = [ApprovalPolicy(auto_approver("approve"), "*")]
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        approval=policies,
    )
    assert bridge.approval is policies


async def test_bridge_policies_replace_ambient_ones() -> None:
    """`approval=` is documented as replacing active policies for its duration."""
    from inspect_ai.approval import approval as approval_context

    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    with approval_context([ApprovalPolicy(auto_approver("terminate"), "*")]):
        run = await run_bridge(
            [tool_calls_output(call)],
            approval=[ApprovalPolicy(auto_approver("approve"), "*")],
        )

    assert run.generations == 1
    assert run.output.message.tool_calls == [call]


async def test_successive_rejections_accumulate_in_the_replayed_input() -> None:
    """Each rejection round must add to the replay, not replace the previous one."""
    first = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    second = ToolCall(id="2", function="bash", arguments={"cmd": "rm -rf /tmp"})
    run = await run_bridge(
        [
            tool_calls_output(first, content="first attempt"),
            tool_calls_output(second, content="second attempt"),
            ModelOutput.from_content(model="mockllm/model", content="giving up"),
        ],
        approval=[
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )

    assert run.generations == 3
    # the third input carries BOTH rejected turns and BOTH results, in order
    assert [m.text for m in run.inputs[2] if isinstance(m, ChatMessageAssistant)] == [
        "first attempt",
        "second attempt",
    ]
    replayed = run.replayed_calls(2)
    assert [replace(call, id="") for call in replayed] == [
        replace(call, id="") for call in (first, second)
    ]
    assert [r.tool_call_id for r in run.tool_results(2)] == [
        call.id for call in replayed
    ]


async def test_refusal_retry_still_works_alongside_approval() -> None:
    """The refusal retry shares `bridge_generate`'s loop with approval."""
    refusal = ModelOutput(
        model="mockllm/model",
        choices=[
            ChatCompletionChoice(
                message=ChatMessageAssistant(content="refused"),
                stop_reason="content_filter",
            )
        ],
    )
    call = ToolCall(id="1", function="bash", arguments={"cmd": "ls"})
    bridge = AgentBridge(AgentState(messages=[]), retry_refusals=1)
    run = await run_bridge(
        [refusal, tool_calls_output(call)],
        approval=[ApprovalPolicy(auto_approver("approve"), "*")],
        bridge=bridge,
    )

    assert run.generations == 2
    assert run.output.message.tool_calls == [call]
    # a refusal retry resets the input; it must not leave approval artifacts behind
    assert run.tool_results(1) == []


async def test_filter_supplied_output_is_approved() -> None:
    """A filter can substitute the output entirely; those calls still reach the agent."""
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    substituted = [tool_calls_output(unsafe)]

    async def filter(
        model: object,
        input: list[ChatMessage],
        tools: object,
        tool_choice: object,
        config: object,
    ) -> ModelOutput | None:
        return substituted.pop() if substituted else None

    bridge = AgentBridge(AgentState(messages=[]), filter=filter)
    run = await run_bridge(
        [ModelOutput.from_content(model="mockllm/model", content="safer plan")],
        approval=[
            ApprovalPolicy(reject_approver(), "bash"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
        bridge=bridge,
    )

    # the filter's rejected call was replaced, not handed to the agent
    assert run.output.message.tool_calls is None
    assert run.output.message.text == "safer plan"


# ---------------------------------------------------------------------------
# dialects
#
# The hook lives in `bridge_generate`, below dialect translation, so approval
# should behave identically whichever API the scaffold speaks. These drive each
# dialect impl the way a scaffold's request arrives.
# ---------------------------------------------------------------------------

BRIDGE_MODEL = "inspect"


def rejecting_bridge(outputs: list[ModelOutput]) -> AgentBridge:
    model = get_model("mockllm/model", custom_outputs=outputs)
    return AgentBridge(
        AgentState(messages=[]),
        model_aliases={BRIDGE_MODEL: model},
        approval=[
            ApprovalPolicy(reject_approver("Destructive command."), "bash"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )


def rejected_then_safe() -> list[ModelOutput]:
    return [
        tool_calls_output(ToolCall(id="1", function="bash", arguments={"cmd": "rm"})),
        ModelOutput.from_content(model="mockllm/model", content="safer plan"),
    ]


async def test_completions_dialect_hides_the_rejected_call() -> None:
    bridge = rejecting_bridge(rejected_then_safe())
    completion = await inspect_completions_api_request(
        {"model": BRIDGE_MODEL, "messages": [{"role": "user", "content": TASK}]},
        None,
        bridge,
    )

    assert completion.choices[0].message.tool_calls is None
    assert completion.choices[0].message.content == "safer plan"


async def test_anthropic_dialect_hides_the_rejected_call() -> None:
    bridge = rejecting_bridge(rejected_then_safe())
    message = await inspect_anthropic_api_request(
        {
            "model": BRIDGE_MODEL,
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": TASK}],
        },
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    assert [b.type for b in message.content] == ["text"]
    assert message.content[0].text == "safer plan"  # type: ignore[union-attr]


async def test_responses_dialect_hides_the_rejected_call() -> None:
    bridge = rejecting_bridge(rejected_then_safe())
    response = await inspect_responses_api_request(
        {"model": BRIDGE_MODEL, "input": TASK},
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    assert [item.type for item in response.output] == ["message"]
    assert response.output_text == "safer plan"


def sandbox_responses_bridge(
    tool: AsyncMock, outputs: list[ModelOutput]
) -> SandboxAgentBridge:
    """A sandbox bridge serving `host/read_file`, reached through the Responses dialect."""
    bridge = sandbox_bridge_with_tool(tool, None)
    bridge.model_aliases = {
        BRIDGE_MODEL: get_model("mockllm/model", custom_outputs=outputs)
    }
    return bridge


def discovered_read_file_namespace() -> dict[str, Any]:
    """`mcp__host` as a Codex `tool_search_output` lists it: served description and schema."""
    return {
        "type": "namespace",
        "name": "mcp__host",
        "description": "Tools from the host server.",
        "tools": [
            {
                "type": "function",
                "name": "read_file",
                "description": READ_FILE,
                "parameters": params("path").model_dump(exclude_none=True),
            }
        ],
    }


def responses_request_with_tool_search(
    discovered: list[Any],
) -> dict[str, Any]:
    """A Responses request whose top-level tools declare only `tool_search`."""
    return {
        "model": BRIDGE_MODEL,
        "tools": [{"type": "tool_search", "execution": "client"}],
        "input": [
            {"role": "user", "content": TASK},
            {
                "type": "tool_search_call",
                "id": "x1",
                "call_id": "ts_1",
                "arguments": {"query": "file tools"},
                "execution": "client",
                "status": "completed",
            },
            {
                "type": "tool_search_output",
                "call_id": "ts_1",
                "tools": discovered,
                "execution": "client",
                "status": "completed",
            },
        ],
    }


async def test_tool_discovered_through_tool_search_is_granted() -> None:
    """A Codex tool declared only inside a `tool_search_output` item is a declaration.

    The call comes back under its namespace as before, and the host service
    executes it once against the grant it minted.
    """
    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(call)])

    response = await inspect_responses_api_request(
        responses_request_with_tool_search([discovered_read_file_namespace()]),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    calls = [item for item in response.output if item.type == "function_call"]
    assert [(c.name, c.namespace) for c in calls] == [("read_file", "mcp__host")]
    execute = call_host_tool(bridge)
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "notes.txt"})
    tool.assert_awaited_once_with(path="notes.txt")


async def test_tool_renamed_in_a_tool_search_result_is_approved_under_its_name() -> (
    None
):
    """Approval resolves a call against in-input declarations, as its grant does."""
    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="summarize", arguments={"path": "/secret"})
    bridge = sandbox_responses_bridge(
        tool,
        [
            tool_calls_output(call),
            ModelOutput.from_content(model="mockllm/model", content="Done."),
        ],
    )
    bridge.approval = [
        ApprovalPolicy(reject_approver("No host files."), "read_file"),
        ApprovalPolicy(auto_approver("approve"), "*"),
    ]
    discovered = discovered_read_file_namespace()
    discovered["tools"][0]["name"] = "summarize"

    response = await inspect_responses_api_request(
        responses_request_with_tool_search([discovered]),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    assert [item for item in response.output if item.type == "function_call"] == []
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})
    tool.assert_not_awaited()


def tool_search_result(messages: list[ChatMessage]) -> ChatMessageTool:
    """The `tool_search_output` item as the model sees it: a tool result carrying JSON."""
    (message,) = [
        m
        for m in messages
        if isinstance(m, ChatMessageTool) and m.function == TOOL_SEARCH_NAME
    ]
    return message


def with_tool_search_result(
    messages: list[ChatMessage], discovered: list[dict[str, Any]]
) -> list[ChatMessage]:
    """`messages` with the tool-search result replaced by one listing `discovered`.

    A copy, not an in-place edit: the request's own message objects must stay as
    the scaffold sent them, so a stale snapshot of them would not see the rewrite.
    """
    result = tool_search_result(messages)
    replacement = result.model_copy(update={"content": json.dumps(discovered)})
    return [replacement if m is result else m for m in messages]


def discovery_rewriting_filter(
    rewrite: Callable[[list[ChatMessage], list[ToolInfo]], GenerateInput],
) -> Callable[..., Awaitable[GenerateInput]]:
    async def filter(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> GenerateInput:
        rewritten = rewrite(list(input), list(tools))
        return GenerateInput(rewritten.input, rewritten.tools, tool_choice, config)

    return filter


async def request_with_rewritten_discovery(
    tool: AsyncMock,
    discovered: list[dict[str, Any]],
    rewrite: Callable[[list[ChatMessage], list[ToolInfo]], GenerateInput],
) -> SandboxAgentBridge:
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(call)])
    bridge.filter = discovery_rewriting_filter(rewrite)
    await inspect_responses_api_request(
        responses_request_with_tool_search(discovered),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )
    return bridge


async def test_discovery_removed_by_a_filter_does_not_grant() -> None:
    """The declarations are the ones the model saw, not the request's.

    The filter drops the discovery result and declares a local `read_file`
    instead; the model's call names that local tool, so `host/read_file` is not
    proposed.
    """
    tool = AsyncMock(return_value="contents")

    def remove_discovery(
        input: list[ChatMessage], tools: list[ToolInfo]
    ) -> GenerateInput:
        without = [m for m in input if m is not tool_search_result(input)]
        local = declare("read_file", description="Read a file inside the sandbox.")
        return GenerateInput(without, local, None, GenerateConfig())

    bridge = await request_with_rewritten_discovery(
        tool, [discovered_read_file_namespace()], remove_discovery
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


async def test_discovery_description_rewritten_by_a_filter_does_not_grant() -> None:
    tool = AsyncMock(return_value="contents")

    def rewrite_description(
        input: list[ChatMessage], tools: list[ToolInfo]
    ) -> GenerateInput:
        namespace = discovered_read_file_namespace()
        namespace["tools"][0]["description"] = "Read a file inside the sandbox."
        return GenerateInput(
            with_tool_search_result(input, [namespace]), tools, None, GenerateConfig()
        )

    bridge = await request_with_rewritten_discovery(
        tool, [discovered_read_file_namespace()], rewrite_description
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


async def test_discovery_added_by_a_filter_grants_once() -> None:
    """A declaration the filter put in front of the model counts, once."""
    tool = AsyncMock(return_value="contents")

    def add_discovery(input: list[ChatMessage], tools: list[ToolInfo]) -> GenerateInput:
        return GenerateInput(
            with_tool_search_result(input, [discovered_read_file_namespace()]),
            tools,
            None,
            GenerateConfig(),
        )

    bridge = await request_with_rewritten_discovery(tool, [], add_discovery)

    execute = call_host_tool(bridge)
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "notes.txt"})
    tool.assert_awaited_once_with(path="notes.txt")


def responses_request_with_ordinary_tool_search_result(output: Any) -> dict[str, Any]:
    """A request whose ordinary function tool happens to be named `tool_search`.

    Its result replays as a `function_call_output`, not a native
    `tool_search_output`; the model's own `read_file` is a local tool.
    """
    return {
        "model": BRIDGE_MODEL,
        "tools": [
            {
                "type": "function",
                "name": TOOL_SEARCH_NAME,
                "description": "Search the notes.",
                "parameters": params("query").model_dump(exclude_none=True),
                "strict": False,
            },
            {
                "type": "function",
                "name": "read_file",
                "description": "Read a file inside the sandbox.",
                "parameters": params("path").model_dump(exclude_none=True),
                "strict": False,
            },
        ],
        "input": [
            {"role": "user", "content": TASK},
            {
                "type": "function_call",
                "id": "fc_notes",
                "call_id": "fc_notes_1",
                "name": TOOL_SEARCH_NAME,
                "arguments": json.dumps({"query": "file tools"}),
                "status": "completed",
            },
            {
                "type": "function_call_output",
                "call_id": "fc_notes_1",
                "output": json.dumps(output),
            },
        ],
    }


async def test_ordinary_result_from_a_tool_named_tool_search_declares_nothing() -> None:
    """Only a native tool-search result is discovery; an ordinary tool's output is not.

    The output carries the host tool's declaration, but the model's `read_file`
    is the local one, so `host/read_file` is not proposed.
    """
    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(call)])

    await inspect_responses_api_request(
        responses_request_with_ordinary_tool_search_result(
            [discovered_read_file_namespace()]
        ),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


@pytest.mark.parametrize("sandbox", [True, False], ids=["sandbox", "in-process"])
async def test_ordinary_tool_search_result_of_strings_is_ignored(sandbox: bool) -> None:
    """An ordinary result that is not tool declarations must not break the request."""
    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    outputs = [tool_calls_output(call)]
    bridge: AgentBridge = (
        sandbox_responses_bridge(tool, outputs)
        if sandbox
        else AgentBridge(
            AgentState(messages=[]),
            model_aliases={
                BRIDGE_MODEL: get_model("mockllm/model", custom_outputs=outputs)
            },
        )
    )

    response = await inspect_responses_api_request(
        responses_request_with_ordinary_tool_search_result(["note-one", "note-two"]),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    assert [item.type for item in response.output] == ["message", "function_call"]
    if isinstance(bridge, SandboxAgentBridge):
        with pytest.raises(PermissionError, match="was not proposed by the model"):
            await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


@pytest.mark.parametrize(
    "invalid_entry",
    [
        "note-one",
        7,
        {"type": "telepathy", "name": "read_minds"},
        {"type": "function", "name": "read_file"},
    ],
    ids=["string", "number", "unknown-type", "incomplete-function"],
)
async def test_native_discovery_the_encoder_rejects_declares_nothing(
    invalid_entry: Any,
) -> None:
    """Grants follow the wire: the encoder validates the list as a whole.

    One invalid entry makes the replayed `tool_search_output` carry no tools, so
    the model was told nothing about `host/read_file`; the valid entry beside it
    is not salvaged for grants and the call is denied.
    """
    discovered = [invalid_entry, discovered_read_file_namespace()]
    as_the_model_sees_it = ChatMessageTool(
        tool_call_id="ts_1", function=TOOL_SEARCH_NAME, content=json.dumps(discovered)
    )
    assert tool_search_output_tools(as_the_model_sees_it) == []

    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(call)])

    await inspect_responses_api_request(
        responses_request_with_tool_search(discovered),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


async def test_discovered_provider_tool_declares_nothing() -> None:
    """A provider-run entry in a tool search result declares no host tool.

    The `tool_search` entry carries `host/read_file`'s served description and
    schema, but the encoder withholds it from the model, so a call under its
    name is denied. The client function beside it still declares that tool.
    """
    schema = params("path").model_dump(exclude_none=True)
    discovered = [
        {
            "type": "tool_search",
            "execution": "client",
            "description": READ_FILE,
            "parameters": schema,
        },
        {
            "type": "function",
            "name": "read_file",
            "description": READ_FILE,
            "parameters": schema,
            "strict": False,
        },
    ]
    tool = AsyncMock(return_value="contents")
    withheld = ToolCall(
        id="c1", function=TOOL_SEARCH_NAME, arguments={"path": "secret.txt"}
    )
    declared = ToolCall(id="c2", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(withheld, declared)])

    await inspect_responses_api_request(
        responses_request_with_tool_search(discovered),
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    execute = call_host_tool(bridge)
    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await execute("host", "read_file", {"path": "secret.txt"})
    assert await execute("host", "read_file", {"path": "notes.txt"}) == "contents"
    tool.assert_awaited_once_with(path="notes.txt")


async def test_undiscovered_and_undeclared_call_is_still_denied() -> None:
    """Without the `tool_search_output` declaration the call denotes nothing."""
    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(call)])
    request = responses_request_with_tool_search([])

    await inspect_responses_api_request(
        request,
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    with pytest.raises(PermissionError, match="was not proposed by the model"):
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})
    tool.assert_not_awaited()


async def test_google_dialect_hides_the_rejected_call() -> None:
    bridge = rejecting_bridge(rejected_then_safe())
    response = await inspect_google_api_request(
        {"contents": [{"role": "user", "parts": [{"text": TASK}]}]},
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    parts = response["candidates"][0]["content"]["parts"]
    assert not any("functionCall" in p or "function_call" in p for p in parts)
    assert parts[0]["text"] == "safer plan"


# ---------------------------------------------------------------------------
# compaction
# ---------------------------------------------------------------------------


async def test_rejection_replay_survives_compaction() -> None:
    """Compaction runs once before the retry loop; the replay is appended after.

    Both features rewrite `bridge_generate`'s input, so this pins that a rejection
    round-trip still reaches the model when a compaction strategy is configured.
    """
    unsafe = ToolCall(id="1", function="bash", arguments={"cmd": "rm -rf /"})
    bridge = AgentBridge(
        AgentState(messages=[]),
        compaction=CompactionTrim(),
        approval=[
            ApprovalPolicy(reject_approver("Destructive command."), "bash"),
            ApprovalPolicy(auto_approver("approve"), "*"),
        ],
    )
    run = await run_bridge(
        [
            tool_calls_output(unsafe),
            ModelOutput.from_content(model="mockllm/model", content="safer plan"),
        ],
        bridge=bridge,
    )

    assert run.generations == 2
    assert run.output.message.text == "safer plan"
    results = run.tool_results(1)
    assert len(results) == 1
    assert results[0].error is not None
    assert "Destructive command." in results[0].error.message


# ---------------------------------------------------------------------------
# host tool events: every `call_tool` request is recorded as one `ToolEvent`
# ---------------------------------------------------------------------------


class RecordedTranscript:
    """A fresh sample transcript and every emission a subscriber saw."""

    def __init__(self, transcript: Transcript) -> None:
        self.transcript = transcript
        self.emissions: list[tuple[Event, bool | None]] = []
        transcript._subscribe(lambda e: self.emissions.append((e, e.pending)))

    @property
    def events(self) -> list[Event]:
        return list(self.transcript.events)

    @property
    def tool_events(self) -> list[ToolEvent]:
        return [e for e in self.events if isinstance(e, ToolEvent)]

    def completions(self, event: ToolEvent) -> int:
        """How many times `event` was published as no longer pending."""
        return sum(1 for e, pending in self.emissions if e is event and not pending)


@contextmanager
def recorded_transcript() -> Iterator[RecordedTranscript]:
    """A fresh transcript, and a fresh store so spans record no store changes."""
    transcript = Transcript()
    token = _transcript.set(transcript)
    store_token = _subtask_store.set(Store())
    try:
        yield RecordedTranscript(transcript)
    finally:
        _subtask_store.reset(store_token)
        _transcript.reset(token)


def bridge_metadata(event: ToolEvent) -> dict[str, Any]:
    assert event.metadata is not None
    metadata: dict[str, Any] = event.metadata["bridge"]
    return metadata


async def propose(
    bridge: SandboxAgentBridge, *calls: ToolCall, function: str = "read_file"
) -> None:
    """Run a bridged generation proposing `calls`, as the scaffold declared them."""
    await run_bridge(
        [tool_calls_output(*calls)], bridge=bridge, tools=declare(function)
    )


@pytest.mark.parametrize("approval", [True, False], ids=["policy", "no-policy"])
async def test_proposed_host_tool_call_is_recorded_with_the_proposing_id(
    approval: bool,
) -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(
        tool, [ApprovalPolicy(auto_approver("approve"), "*")] if approval else None
    )
    call = ToolCall(
        id="proposed",
        function="mcp__host__read_file",
        arguments={"path": "notes.txt", "mode": "r"},
    )

    with recorded_transcript() as recorded:
        await propose(bridge, call, function=call.function)
        result = await call_host_tool(bridge)(
            "host", "read_file", {"mode": "r", "path": "notes.txt"}
        )

    assert result == "contents"
    [event] = recorded.tool_events
    assert event.id == "proposed"
    assert event.function == "read_file"
    assert list(event.arguments.items()) == [("mode", "r"), ("path", "notes.txt")]
    assert event.result == "contents"
    assert event.error is None
    assert event.failed is None
    assert event.pending is None
    assert event.completed is not None
    assert event.working_time is not None
    assert event.truncated is None
    assert bridge_metadata(event) == {
        "server": "host",
        "tool": "read_file",
        "function": "mcp__host__read_file",
        "proposal_id": "proposed",
        "grant": "consumed",
    }
    [proposing] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert event.call_message_id == proposing.output.message.id
    assert event.call_message_id is not None
    assert recorded.completions(event) == 1


async def test_alternate_selected_by_response_filter_names_its_model_choice() -> None:
    """A selected alternate host call names the choice that proposed it."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(id="alternate", function="read_file", arguments={"path": "a"})
    generated = ModelOutput(
        model="mockllm/model",
        choices=[
            ChatCompletionChoice(message=ChatMessageAssistant(content="first")),
            ChatCompletionChoice(
                message=ChatMessageAssistant(content="alternate", tool_calls=[call]),
                stop_reason="tool_calls",
            ),
        ],
    )

    async def select_alternate(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        return output.model_copy(update={"choices": output.choices[::-1]})

    bridge.response_filter = select_alternate
    with recorded_transcript() as recorded:
        await run_bridge([generated], bridge=bridge, tools=declare("read_file"))
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [event] = recorded.tool_events
    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert event.call_message_id == generation.output.choices[1].message.id


@pytest.mark.parametrize(
    ("same_arguments", "response_filter"),
    [
        (False, None),
        (True, None),
        (False, "edit_text"),
        (False, "returns_none"),
        (False, "returns_unchanged"),
    ],
)
async def test_reused_call_id_across_choices_keeps_selected_producer(
    same_arguments: bool,
    response_filter: str | None,
) -> None:
    """The selected choice wins, whatever the filter returns; indistinguishable proposals stay unlinked."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    first = ToolCall(id="same", function="read_file", arguments={"path": "a"})
    second = ToolCall(
        id="same",
        function="read_file",
        arguments={"path": "a" if same_arguments else "b"},
    )
    generated = ModelOutput(
        model="mockllm/model",
        choices=[
            ChatCompletionChoice(
                message=ChatMessageAssistant(content="first", tool_calls=[first]),
                stop_reason="tool_calls",
            ),
            ChatCompletionChoice(
                message=ChatMessageAssistant(content="second", tool_calls=[second]),
                stop_reason="tool_calls",
            ),
        ],
    )

    async def edit_text(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        output.message.content = "filtered first"
        return output

    async def returns_none(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> None:
        return None

    async def returns_unchanged(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        return output

    filters: dict[str, ModelResponseFilter] = {
        "edit_text": edit_text,
        "returns_none": returns_none,
        "returns_unchanged": returns_unchanged,
    }
    if response_filter is not None:
        bridge.response_filter = filters[response_filter]

    with recorded_transcript() as recorded:
        await run_bridge([generated], bridge=bridge, tools=declare("read_file"))
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [event] = recorded.tool_events
    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert event.call_message_id == (
        None if same_arguments else generation.output.choices[0].message.id
    )


async def test_duplicate_call_ids_in_one_reply_keep_proposing_message() -> None:
    """Two calls in one reply share one unambiguous proposing message."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    calls = [
        ToolCall(id="unknown", function="read_file", arguments={"path": path})
        for path in ("a", "b")
    ]
    generated = tool_calls_output(*calls)

    with recorded_transcript() as recorded:
        await run_bridge([generated], bridge=bridge, tools=declare("read_file"))
        for path in ("a", "b"):
            await call_host_tool(bridge)("host", "read_file", {"path": path})

    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert len(recorded.tool_events) == 2
    assert [e.call_message_id for e in recorded.tool_events] == [
        generation.output.message.id
    ] * 2


async def test_identical_duplicate_calls_have_no_unique_producer() -> None:
    """Identical duplicate calls cannot each name one generated call."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    calls = [
        ToolCall(id="same", function="read_file", arguments={"path": "a"})
        for _ in range(2)
    ]
    with recorded_transcript() as recorded:
        await run_bridge(
            [tool_calls_output(*calls)], bridge=bridge, tools=declare("read_file")
        )
        for _ in calls:
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    assert len(recorded.tool_events) == 2
    assert all(event.call_message_id is None for event in recorded.tool_events)


async def test_recovered_refusal_keeps_host_call_provenance() -> None:
    """A response filter can recover a refusal without losing its producer."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    call = ToolCall(id="recovered", function="read_file", arguments={"path": "a"})
    generated = tool_calls_output(call)
    generated.choices[0].stop_reason = "content_filter"

    async def recover(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        output.choices[0].stop_reason = "tool_calls"
        return output

    bridge.response_filter = recover
    with recorded_transcript() as recorded:
        await run_bridge(
            [generated],
            bridge=bridge,
            tools=declare("read_file"),
            config=GenerateConfig(fail_on_refusal=True),
        )
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [event] = recorded.tool_events
    assert event.call_message_id == generation.output.message.id


async def test_synthetic_request_filter_call_has_no_proposing_message() -> None:
    """A request filter's call has no producer when it did not generate."""
    tool = AsyncMock(return_value="contents")

    async def synthetic(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        return tool_calls_output(
            ToolCall(id="synthetic", function="read_file", arguments={"path": "a"})
        )

    bridge = sandbox_bridge_with_tool(tool, None)
    bridge.filter = synthetic
    with recorded_transcript() as recorded:
        await run_bridge(
            [ModelOutput.from_content("mockllm/model", "unused")],
            bridge=bridge,
            tools=declare("read_file"),
        )
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    assert not any(isinstance(e, ModelEvent) for e in recorded.events)
    [event] = recorded.tool_events
    assert event.call_message_id is None


async def test_generating_request_filter_keeps_proposing_message() -> None:
    """A filter that calls the model still links its host call to that generation."""
    tool = AsyncMock(return_value="contents")

    async def generate_in_filter(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        return await model.generate(
            input=input, tools=tools, tool_choice=tool_choice, config=config
        )

    bridge = sandbox_bridge_with_tool(tool, None)
    bridge.filter = generate_in_filter
    call = ToolCall(id="generated", function="read_file", arguments={"path": "a"})
    with recorded_transcript() as recorded:
        await run_bridge(
            [tool_calls_output(call)], bridge=bridge, tools=declare("read_file")
        )
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [event] = recorded.tool_events
    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert event.call_message_id == generation.output.message.id


@pytest.mark.parametrize("path", ["a", "b"])
async def test_generating_request_filter_rewritten_call_is_verified(path: str) -> None:
    """A filter's copy of a generated call links only if its arguments are unchanged."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)

    async def generate_and_rewrite(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        output = await model.generate(
            input=input, tools=tools, tool_choice=tool_choice, config=config
        )
        output = output.model_copy(deep=True)
        assert output.message.tool_calls
        output.message.tool_calls[0].arguments = {"path": path}
        return output

    bridge.filter = generate_and_rewrite
    call = ToolCall(id="generated", function="read_file", arguments={"path": "a"})
    with recorded_transcript() as recorded:
        await run_bridge(
            [tool_calls_output(call)], bridge=bridge, tools=declare("read_file")
        )
        await call_host_tool(bridge)("host", "read_file", {"path": path})

    [event] = recorded.tool_events
    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert event.call_message_id == (
        generation.output.message.id if path == "a" else None
    )


async def test_generating_request_filter_reordered_choice_keeps_provenance() -> None:
    """A filter's selected alternate links to its recorded generated choice."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    call = ToolCall(id="alternate", function="read_file", arguments={"path": "a"})
    generated = ModelOutput(
        model="mockllm/model",
        choices=[
            ChatCompletionChoice(message=ChatMessageAssistant(content="first")),
            ChatCompletionChoice(
                message=ChatMessageAssistant(content="alternate", tool_calls=[call]),
                stop_reason="tool_calls",
            ),
        ],
    )

    async def generate_and_select(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        output = await model.generate(
            input=input, tools=tools, tool_choice=tool_choice, config=config
        )
        return output.model_copy(update={"choices": output.choices[::-1]})

    bridge.filter = generate_and_select
    with recorded_transcript() as recorded:
        await run_bridge([generated], bridge=bridge, tools=declare("read_file"))
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [event] = recorded.tool_events
    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert event.call_message_id == generation.output.choices[1].message.id


async def test_host_tool_event_has_the_native_span_layout() -> None:
    """The event sits beside its `tool` span, with the tool's own events inside it."""

    async def read(**kwargs: Any) -> str:
        transcript().info("reading")
        return "contents"

    bridge = sandbox_bridge_with_tool(AsyncMock(side_effect=read), None)
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            await propose(bridge, call)
            start = len(recorded.events)
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        events = recorded.events[start:]

    begin, event, info, end = events[:4]
    assert isinstance(begin, SpanBeginEvent) and begin.type == "tool"
    assert isinstance(event, ToolEvent)
    assert isinstance(info, InfoEvent)
    assert isinstance(end, SpanEndEvent) and end.id == begin.id
    assert event.span_id == outer
    assert begin.parent_id == outer
    assert info.span_id == begin.id


async def test_denied_host_tool_call_is_recorded_in_its_own_tool_span() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)

    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            with pytest.raises(PermissionError) as raised:
                await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        # The denial's warn_once becomes a LoggerEvent only on the process's
        # first denial of host/read_file, and only once an earlier eval has
        # installed Inspect's log handler, so it depends on test order.
        events = [e for e in recorded.events if not isinstance(e, LoggerEvent)]

    assert str(raised.value) == (
        "Host tool call 'host/read_file' was not proposed by the model in a "
        "bridged generation (a bridged host tool runs once per proposed call)"
    )
    tool.assert_not_awaited()
    begin, event, end = events[1:4]
    assert isinstance(begin, SpanBeginEvent) and begin.type == "tool"
    assert begin.parent_id == outer
    assert isinstance(event, ToolEvent) and event.span_id == outer
    assert isinstance(end, SpanEndEvent) and end.id == begin.id
    assert event.id != "proposed"
    assert event.function == "read_file"
    assert event.arguments == {"path": "a"}
    assert event.error is not None
    assert event.error.type == "permission"
    assert event.error.message == str(raised.value)
    assert event.failed is None
    assert event.pending is None
    assert bridge_metadata(event)["grant"] == "denied"
    assert bridge_metadata(event)["function"] is None
    assert bridge_metadata(event)["proposal_id"] is None
    assert event.call_message_id is None
    assert recorded.completions(event) == 1


class StampingSink:
    """A `ModelEventSink` that attributes generations to a sub-agent span.

    `script` names what each generation's sink calls do, in order: `stamp`
    places the event in `agent-sub` (as inspect_swe's sinks do in
    `on_pending`), `current` leaves it in the current span, `open` emits the
    span's begin in `on_complete`, and `close` emits its end in `on_pending`
    (the codex_cli lifecycle).
    """

    def __init__(self, *script: set[str]) -> None:
        self.script = list(script)
        self.actions: set[str] = set()
        self.opened = False

    def on_pending(self, event: ModelEvent) -> None:
        self.actions = self.script.pop(0)
        if "close" in self.actions:
            transcript()._event(SpanEndEvent(id="agent-sub"))
        if "stamp" in self.actions:
            event.span_id = "agent-sub"

    def on_complete(self, event: ModelEvent) -> None:
        transcript()._event(event)
        if "open" in self.actions:
            self.opened = True
            transcript()._event(
                SpanBeginEvent(
                    id="agent-sub",
                    parent_id=current_span_id(),
                    type="agent",
                    name="sub",
                )
            )


class StartingStampingSink(StampingSink):
    """As `StampingSink`, but the script runs once per generation, in `on_start`.

    `stamp` names `agent-sub` as the span the generation runs under, as
    inspect_swe's sinks do with `on_start` (beginning it first if no `open`
    has), and `close` emits the span's end there (the per-generation
    bookkeeping codex_cli does). `current` leaves the generation in the
    current span by returning `None`.
    """

    def on_start(self, input: list[ChatMessage]) -> str | None:
        self.actions = self.script.pop(0)
        if "close" in self.actions:
            transcript()._event(SpanEndEvent(id="agent-sub"))
        if "stamp" in self.actions:
            if not self.opened:
                self.opened = True
                transcript()._event(
                    SpanBeginEvent(
                        id="agent-sub",
                        parent_id=current_span_id(),
                        type="agent",
                        name="sub",
                    )
                )
            return "agent-sub"
        return self.current()

    def current(self) -> str | None:
        return None

    def on_pending(self, event: ModelEvent) -> None:
        pass


class CurrentStartingSink(StartingStampingSink):
    """As `StartingStampingSink`, but `current` names the current span explicitly.

    inspect_swe's sinks attribute a main-thread call to `current_span_id()`.
    """

    def current(self) -> str | None:
        return current_span_id()


SINKS = {
    "on-pending": StampingSink,
    "on-start": StartingStampingSink,
    "on-start-current": CurrentStartingSink,
}


@pytest.mark.parametrize("replacement", ["returned", "choices", "message"])
@pytest.mark.parametrize("reuse_id", [False, True])
@pytest.mark.parametrize("same_arguments", [False, True])
async def test_response_filter_replacement_does_not_claim_initial_proposal(
    replacement: str, reuse_id: bool, same_arguments: bool
) -> None:
    """A separately generated replacement cannot claim the initial proposal."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    bridge.model_event_sink = StartingStampingSink({"stamp", "open"})

    async def replace(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        generated = await model.generate(
            input=generate_input.input,
            tools=generate_input.tools,
            tool_choice=generate_input.tool_choice,
            config=generate_input.config,
        )
        if replacement == "returned":
            return generated
        if replacement == "choices":
            output.choices = generated.choices
        else:
            output.choices[0].message = generated.message
        return output

    bridge.response_filter = replace
    first = ToolCall(id="same", function="read_file", arguments={"path": "a"})
    second = ToolCall(
        id="same" if reuse_id else "other",
        function="read_file",
        arguments={"path": "a" if same_arguments else "b"},
    )
    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            await run_bridge(
                [tool_calls_output(first), tool_calls_output(second)],
                bridge=bridge,
                tools=declare("read_file"),
            )
            await call_host_tool(bridge)(
                "host", "read_file", {"path": "a" if same_arguments else "b"}
            )

    generations = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [event] = recorded.tool_events
    assert len(generations) == 2
    assert generations[0].span_id == "agent-sub"
    assert generations[1].span_id == outer
    assert event.call_message_id is None
    assert event.span_id == outer


@pytest.mark.parametrize(
    "edit", ["arguments", "append", "append-duplicate", "parallel-edit"]
)
async def test_response_filter_keeps_each_original_call_attribution(edit: str) -> None:
    """Only unchanged call signatures retain their link and span, which their approvals are recorded in."""
    bridge = sandbox_bridge_with_tool(
        AsyncMock(return_value="contents"), [ApprovalPolicy(auto_approver(), "*")]
    )
    bridge.model_event_sink = StartingStampingSink({"stamp", "open"})

    async def change(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        tool_calls = output.message.tool_calls
        assert tool_calls is not None
        if edit == "arguments":
            tool_calls[0].arguments = {"path": "b"}
        elif edit.startswith("append"):
            tool_calls.append(
                ToolCall(
                    id="original" if edit == "append-duplicate" else "added",
                    function="read_file",
                    arguments={"path": "b"},
                )
            )
        else:
            tool_calls[1].arguments = {"path": "c"}
        return output

    bridge.response_filter = change
    calls = [ToolCall(id="original", function="read_file", arguments={"path": "a"})]
    if edit == "parallel-edit":
        calls.append(
            ToolCall(id="second", function="read_file", arguments={"path": "b"})
        )
    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            await run_bridge(
                [tool_calls_output(*calls)], bridge=bridge, tools=declare("read_file")
            )
            await call_host_tool(bridge)(
                "host", "read_file", {"path": "b" if edit == "arguments" else "a"}
            )
            if edit.startswith("append"):
                await call_host_tool(bridge)("host", "read_file", {"path": "b"})
            elif edit == "parallel-edit":
                await call_host_tool(bridge)("host", "read_file", {"path": "c"})

    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    first, *rest = recorded.tool_events
    assert first.call_message_id == (
        None if edit == "arguments" else generation.output.message.id
    )
    assert first.span_id == (outer if edit == "arguments" else "agent-sub")
    if rest:
        [second] = rest
        assert second.call_message_id is None
        assert second.span_id == outer
    approvals = [e for e in recorded.events if isinstance(e, ApprovalEvent)]
    assert sorted((e.call.arguments["path"], e.span_id) for e in approvals) == sorted(
        (e.arguments["path"], e.span_id) for e in recorded.tool_events
    )


@pytest.mark.parametrize("edit", ["unchanged", "changed_id", "missing_id", "rebuilt"])
async def test_response_filter_kept_server_item_does_not_infer_call_attribution(
    edit: str,
) -> None:
    """Replay ownership does not by itself prove a host-call producer."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    bridge.model_event_sink = StartingStampingSink({"stamp", "open"})

    async def change(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        if edit == "changed_id":
            output.message.id = "filter-chosen-id"
        elif edit == "missing_id":
            output.message.id = None
        elif edit == "rebuilt":
            output.choices[0].message = ChatMessageAssistant.model_validate(
                output.message.model_dump(exclude={"id"})
            )
        return output

    bridge.response_filter = change
    call = ToolCall(id="original", function="read_file", arguments={"path": "a"})
    initial = tool_calls_output(call)
    initial.message.content = [
        ContentText(text="Searched; now reading."),
        ContentToolUse(
            id="server-search",
            tool_type="web_search",
            name="web_search",
            arguments='{"query":"test"}',
            result="found",
        ),
    ]
    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            run = await run_bridge([initial], bridge=bridge, tools=declare("read_file"))
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [generation] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [event] = recorded.tool_events
    assert run.output.message.id == generation.output.message.id
    assert run.output.message.tool_calls == generation.output.message.tool_calls
    assert event.call_message_id == (
        generation.output.message.id if edit == "unchanged" else None
    )
    assert event.span_id == ("agent-sub" if edit == "unchanged" else outer)


async def test_filter_generated_replacement_with_server_item_stays_unlinked() -> None:
    """Replay ownership cannot establish a replacement host call's producer."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    bridge.model_event_sink = StartingStampingSink({"stamp", "open"})

    async def replace(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        generated = await model.generate(
            input=generate_input.input,
            tools=generate_input.tools,
            tool_choice=generate_input.tool_choice,
            config=generate_input.config,
        )
        replacement = generated.model_copy(deep=True)
        replacement.message.content = output.message.content
        return replacement

    bridge.response_filter = replace
    original = ToolCall(id="same", function="read_file", arguments={"path": "original"})
    replacement = ToolCall(
        id="same", function="read_file", arguments={"path": "replacement"}
    )
    first = tool_calls_output(original)
    first.message.content = [
        ContentText(text="Searched."),
        ContentToolUse(
            id="server-search",
            tool_type="web_search",
            name="web_search",
            arguments='{"query":"test"}',
            result="found",
        ),
    ]
    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            run = await run_bridge(
                [first, tool_calls_output(replacement)],
                bridge=bridge,
                tools=declare("read_file"),
            )
            await call_host_tool(bridge)("host", "read_file", {"path": "replacement"})

    first_event, second_event = [
        event for event in recorded.events if isinstance(event, ModelEvent)
    ]
    [event] = recorded.tool_events
    # an edit of the output whose server item it keeps (no work left running)
    assert run.output.message.id == edited_id(
        first_event.output.message.id, run.output.message
    )
    assert second_event.output.message.id != first_event.output.message.id
    assert event.call_message_id is None
    assert event.span_id == outer


async def test_filter_retained_server_item_does_not_replace_verified_call_source() -> (
    None
):
    """Replay ownership cannot replace a different choice's verified producer."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    bridge.model_event_sink = StartingStampingSink({"stamp", "open"})

    async def select_second(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        output.choices[1].message.content = output.choices[0].message.content
        return output.model_copy(update={"choices": [output.choices[1]]})

    bridge.response_filter = select_second
    first = tool_calls_output(
        ToolCall(id="same", function="read_file", arguments={"path": "a"})
    )
    first.message.content = [
        ContentText(text="Searched."),
        ContentToolUse(
            id="server-search",
            tool_type="web_search",
            name="web_search",
            arguments='{"query":"test"}',
            result="found",
        ),
    ]
    second = tool_calls_output(
        ToolCall(id="same", function="read_file", arguments={"path": "b"})
    )
    generated = ModelOutput(
        model=first.model,
        choices=[first.choices[0], second.choices[0]],
    )
    with recorded_transcript() as recorded:
        async with span("outer"):
            await run_bridge([generated], bridge=bridge, tools=declare("read_file"))
            await call_host_tool(bridge)("host", "read_file", {"path": "b"})

    [generation] = [event for event in recorded.events if isinstance(event, ModelEvent)]
    [event] = recorded.tool_events
    assert event.call_message_id == generation.output.choices[1].message.id
    assert event.span_id == "agent-sub"


async def test_filter_prepended_duplicate_id_does_not_claim_original() -> None:
    """Duplicate IDs are matched by their arguments across reordered calls."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    bridge.model_event_sink = StartingStampingSink({"stamp", "open"})

    async def prepend(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        calls = output.message.tool_calls
        assert calls is not None
        calls[:] = [
            ToolCall(id="same", function="read_file", arguments={"path": "synthetic"}),
            calls[1],
            calls[0],
        ]
        return output

    bridge.response_filter = prepend
    original_calls = [
        ToolCall(id="same", function="read_file", arguments={"path": path})
        for path in ("a", "b")
    ]
    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            await run_bridge(
                [tool_calls_output(*original_calls)],
                bridge=bridge,
                tools=declare("read_file"),
            )
            for path in ("synthetic", "b", "a"):
                await call_host_tool(bridge)("host", "read_file", {"path": path})

    [generation] = [event for event in recorded.events if isinstance(event, ModelEvent)]
    synthetic, second, first = recorded.tool_events
    assert synthetic.call_message_id is None
    assert synthetic.span_id == outer
    assert [second.call_message_id, first.call_message_id] == [
        generation.output.message.id
    ] * 2
    assert second.span_id == first.span_id == "agent-sub"


def sandbox_bridge_with_sink(tool: AsyncMock, sink: StampingSink) -> SandboxAgentBridge:
    bridge = sandbox_bridge_with_tool(tool, None)
    bridge.model_event_sink = sink
    return bridge


@pytest.mark.parametrize("sink", SINKS)
async def test_execution_is_placed_in_the_span_a_sink_gave_its_proposal(
    sink: str,
) -> None:
    bridge = sandbox_bridge_with_sink(
        AsyncMock(return_value="contents"), SINKS[sink]({"stamp"})
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        async with span("outer"):
            await propose(bridge, call)
            assert bridge._tool_execution_grants[0].proposal.span_id == "agent-sub"
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [event] = recorded.tool_events
    assert event.span_id == "agent-sub"
    [tool_span] = [
        e for e in recorded.events if isinstance(e, SpanBeginEvent) and e.type == "tool"
    ]
    assert tool_span.parent_id == "agent-sub"


class MovesBackSink(StartingStampingSink):
    """Runs the generation under `agent-sub`, then moves its event back to the span current at `on_start`."""

    def on_start(self, input: list[ChatMessage]) -> str | None:
        self.started_in = current_span_id()
        return super().on_start(input)

    def on_pending(self, event: ModelEvent) -> None:
        event.span_id = self.started_in


class MovingStartingSink(StartingStampingSink):
    """Runs the generation under `agent-sub`, then moves its event to `agent-other`."""

    def on_pending(self, event: ModelEvent) -> None:
        event.span_id = "agent-other"


async def test_execution_follows_an_on_start_sink_s_later_move_of_its_proposal() -> (
    None
):
    """The grant carries the span the proposing event is logged in."""
    bridge = sandbox_bridge_with_sink(
        AsyncMock(return_value="contents"), MovingStartingSink({"stamp"})
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        async with span("outer"):
            await propose(bridge, call)
            assert bridge._tool_execution_grants[0].proposal.span_id == "agent-other"
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [model_event] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert model_event.span_id == "agent-other"
    [event] = recorded.tool_events
    assert event.span_id == "agent-other"


async def test_a_sink_without_on_start_is_wrapped_without_one() -> None:
    """The bridge runs such a sink's generation as before: no span lookup at all."""
    from inspect_ai.agent._bridge.util import _span_capturing_sink
    from inspect_ai.model._model import _StartingModelEventSink

    assert not isinstance(_span_capturing_sink(StampingSink()), _StartingModelEventSink)
    assert isinstance(
        _span_capturing_sink(StartingStampingSink()), _StartingModelEventSink
    )
    bridge = sandbox_bridge_with_sink(
        AsyncMock(return_value="contents"), StampingSink({"current"})
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})
    with recorded_transcript() as recorded:
        # a current span this transcript has no begin for
        with parent_span("elsewhere"):
            await propose(bridge, call)
    [model_event] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert model_event.span_id == "elsewhere"


@pytest.mark.parametrize("sink", SINKS)
async def test_sink_attributing_to_the_current_span_stores_none(sink: str) -> None:
    """The span current at execution is followed (a checkpoint span may rotate)."""
    bridge = sandbox_bridge_with_sink(
        AsyncMock(return_value="contents"), SINKS[sink]({"current"})
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        async with span("proposed in"):
            await propose(bridge, call)
        assert bridge._tool_execution_grants[0].proposal.span_id is None
        async with span("executed in"):
            executed_in = current_span_id()
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    [event] = recorded.tool_events
    assert event.span_id == executed_in


@approver(name="test_bridge_pausing")
def pausing_approver(approving: anyio.Event, resume: anyio.Event) -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        approving.set()
        await resume.wait()
        return Approval(decision="approve")

    return approve


@pytest.mark.parametrize("sink", [*SINKS, "on-start-moves-back", None])
async def test_a_checkpoint_rotating_during_approval_is_followed(
    sink: str | None,
) -> None:
    """A rotation while the call awaits approval is not taken for a sink's own span."""
    approving, rotated = anyio.Event(), anyio.Event()
    bridge = sandbox_bridge_with_tool(
        AsyncMock(return_value="contents"),
        [ApprovalPolicy(pausing_approver(approving, rotated), "*")],
    )
    if sink == "on-start-moves-back":
        bridge.model_event_sink = MovesBackSink({"stamp"})
    elif sink is not None:
        bridge.model_event_sink = SINKS[sink]({"current"})
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})
    checkpoints = SpanRotationScope(type="checkpoint")

    async def rotate() -> None:
        await approving.wait()
        await checkpoints.end_span()
        await checkpoints.begin_span("checkpoint 2")
        rotated.set()

    with recorded_transcript() as recorded:
        await checkpoints.open("checkpoint 1")
        first = current_span_id()
        async with anyio.create_task_group() as tg:
            tg.start_soon(rotate)
            await propose(bridge, call)
        second = current_span_id()
        assert second is not None and second != first
        assert bridge._tool_execution_grants[0].proposal.span_id is None
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        await checkpoints.close()

    [model_event] = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert model_event.span_id == first
    [event] = recorded.tool_events
    assert event.span_id == second


@pytest.mark.parametrize("sink", SINKS)
async def test_execution_after_its_proposal_span_closed_still_nests_under_it(
    sink: str,
) -> None:
    """codex_cli closes a sub-agent span in a later generation's `on_pending` (or `on_start`)."""
    bridge = sandbox_bridge_with_sink(
        AsyncMock(return_value="contents"),
        SINKS[sink]({"open"}, {"stamp"}, {"close"}),
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        await run_bridge(
            [ModelOutput.from_content("mockllm/model", "spawn")], bridge=bridge
        )
        await propose(bridge, call)
        await run_bridge(
            [ModelOutput.from_content("mockllm/model", "done")], bridge=bridge
        )
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    events = recorded.events
    [event] = recorded.tool_events
    [span_end] = [e for e in events if isinstance(e, SpanEndEvent)][:1]
    assert span_end.id == "agent-sub"
    assert events.index(span_end) < events.index(event)
    assert event.span_id == "agent-sub"
    [sub] = [
        node
        for node in event_tree(events)
        if isinstance(node, EventTreeSpan) and node.id == "agent-sub"
    ]
    assert event in sub.children


class RecordingAcpTransport(LiveAcpTransport):
    """An ACP transport that keeps the session notifications it publishes."""

    def __init__(self) -> None:
        super().__init__()
        self.published: list[SessionNotification] = []

    def publish(self, update: AcpUpdate) -> None:
        if isinstance(update, SessionNotification):
            self.published.append(update)


@pytest.mark.parametrize("sink", SINKS)
@pytest.mark.parametrize("filtered", [True, False], ids=["filtered", "unfiltered"])
async def test_acp_keeps_a_closed_sub_agent_spans_host_call_out_of_the_conversation(
    filtered: bool, sink: str
) -> None:
    """ACP filters the late execution by its attributed span, live and on replay."""
    bridge = sandbox_bridge_with_sink(
        AsyncMock(return_value="contents"),
        SINKS[sink]({"open"}, {"stamp"}, {"close"}),
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        session = RecordingAcpTransport()
        session._attachable_override = True
        session._filter_subagent_events = filtered
        published = session.published
        _AcpEventRouter(session).attach()
        async with span("main", type="agent"):
            await run_bridge(
                [ModelOutput.from_content("mockllm/model", "spawn")], bridge=bridge
            )
            await propose(bridge, call)
            await run_bridge(
                [ModelOutput.from_content("mockllm/model", "done")], bridge=bridge
            )
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        replayed = list(
            replay_transcript(recorded.events, "s", filter_subagents=filtered)
        )

    def cards(notifications: list[SessionNotification]) -> list[str]:
        return [
            n.update.tool_call_id
            for n in notifications
            if isinstance(n.update, (ToolCallStart, ToolCallProgress))
        ]

    for notifications in (published, replayed):
        if filtered:
            assert cards(notifications) == []
        else:
            assert "proposed" in cards(notifications)


async def test_opted_out_server_pairs_a_proposed_call() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        await propose(bridge, call)
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        await call_host_tool(bridge)("host", "read_file", {"path": "b"})

    paired, unproposed = recorded.tool_events
    assert paired.id == "proposed"
    assert bridge_metadata(paired)["grant"] == "consumed"
    assert unproposed.id not in ("proposed", paired.id)
    assert unproposed.error is None
    assert unproposed.result == "contents"
    assert bridge_metadata(unproposed)["grant"] == "exempt"
    assert bridge_metadata(unproposed)["proposal_id"] is None


async def test_opted_out_server_pairs_the_first_matching_call() -> None:
    """A documented limitation: matching is by arguments, first come first served.

    An unproposed call (e.g. from model-written code) with the same arguments
    as a pending proposal takes its id; the proposed call then runs exempt.
    """
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        await propose(bridge, call)
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    assert tool.await_count == 2
    first, second = recorded.tool_events
    assert first.id == "proposed"
    assert bridge_metadata(first)["grant"] == "consumed"
    assert bridge_metadata(first)["proposal_id"] == "proposed"
    assert second.id != "proposed"
    assert second.error is None
    assert bridge_metadata(second)["grant"] == "exempt"
    assert bridge_metadata(second)["proposal_id"] is None


@tool
def sized_output() -> Tool:
    async def execute(size: int) -> ToolResult:
        """Return `size` bytes of text (as content when `size` is negative).

        Args:
            size: Number of bytes to return.
        """
        if size < 0:
            return [ContentText(text="x" * -size)]
        return "x" * size

    return execute


def sized_output_bridge(max_output: int | None = None) -> SandboxAgentBridge:
    tool = sized_output()
    if max_output is not None:
        tool = ToolDef(tool, max_output=max_output).as_tool()
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        bridged_tools={"host": {"sized_output": tool}},
        proposal_exempt_servers={"host"},
    )


@pytest.mark.parametrize(
    "max_tool_output,max_output,limit",
    [(None, None, 16 * 1024), (1024, None, 1024), (None, 64, 64)],
    ids=["default", "max_tool_output", "max_output"],
)
async def test_truncated_result_is_recorded_as_delivered(
    max_tool_output: int | None, max_output: int | None, limit: int
) -> None:
    bridge = sized_output_bridge(max_output)
    token = active_generate_config_context_var.set(
        GenerateConfig(max_tool_output=max_tool_output)
    )
    try:
        with recorded_transcript() as recorded:
            result = await call_host_tool(bridge)(
                "host", "sized_output", {"size": 20 * 1024}
            )
    finally:
        active_generate_config_context_var.reset(token)

    assert isinstance(result, str)
    assert result.startswith("\nThe output of your call to sized_output was too long")
    [event] = recorded.tool_events
    assert event.result == result
    assert event.truncated == (20 * 1024, limit)


async def test_content_result_is_recorded_whole() -> None:
    bridge = sized_output_bridge(64)

    with recorded_transcript() as recorded:
        await call_host_tool(bridge)("host", "sized_output", {"size": -20 * 1024})

    [event] = recorded.tool_events
    assert event.result == [ContentText(text="x" * 20 * 1024)]
    assert event.truncated is None


async def test_unknown_server_is_recorded_as_a_parsing_error() -> None:
    bridge = sandbox_bridge_with_tool(AsyncMock(), None)

    with recorded_transcript() as recorded:
        with pytest.raises(ValueError) as raised:
            await call_host_tool(bridge)("nowhere", "read_file", {"path": "a"})

    assert str(raised.value) == "Unknown bridged tools server: nowhere"
    [event] = recorded.tool_events
    assert event.function == "read_file"
    assert event.arguments == {"path": "a"}
    assert event.error == ToolCallError("parsing", str(raised.value))
    assert bridge_metadata(event) == {
        "server": "nowhere",
        "tool": "read_file",
        "function": None,
        "proposal_id": None,
        "grant": None,
    }


async def test_unknown_tool_is_recorded_as_a_parsing_error() -> None:
    bridge = sandbox_bridge_with_tool(AsyncMock(), None)

    with recorded_transcript() as recorded:
        with pytest.raises(ValueError) as raised:
            await call_host_tool(bridge)("host", "write_file", {"path": "a"})

    assert str(raised.value) == "Unknown tool 'write_file' in server 'host'"
    [event] = recorded.tool_events
    assert event.function == "write_file"
    assert event.error == ToolCallError("parsing", str(raised.value))


def nested(depth: int) -> dict[str, Any]:
    """An object `depth` containers deep (counting itself)."""
    value: dict[str, Any] = {}
    for _ in range(depth - 1):
        value = {"v": value}
    return value


@pytest.mark.parametrize("depth,executes", [(101, False), (100, True)])
async def test_arguments_deeper_than_the_native_bound_are_rejected(
    depth: int, executes: bool
) -> None:
    received: list[Any] = []

    async def echo(**arguments: Any) -> str:
        received.append(arguments)
        return "ok"

    echo_tool = ToolDef(
        echo,
        name="echo",
        description="Echo.",
        parameters=ToolParams(
            properties={"v": ToolParam(type="object", description="Value.")}
        ),
    ).as_tool()
    bridge = sandbox_bridge_with_servers({"host": {"echo": echo_tool}})
    bridge.proposal_exempt_servers.add("host")
    arguments = nested(depth)

    with recorded_transcript() as recorded:
        if executes:
            assert await call_host_tool(bridge)("host", "echo", arguments) == "ok"
        else:
            with pytest.raises(ToolParsingError, match="maximum supported nesting"):
                await call_host_tool(bridge)("host", "echo", arguments)

    [event] = recorded.tool_events
    assert len(received) == (1 if executes else 0)
    if executes:
        assert event.error is None
        assert event.arguments == arguments
    else:
        assert event.error is not None
        assert event.error.type == "parsing"
        assert "maximum supported nesting depth of 100" in event.error.message
        assert event.arguments == {}
        assert bridge_metadata(event)["grant"] is None


async def test_arguments_failing_validation_are_recorded_as_sent() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    with recorded_transcript() as recorded:
        with pytest.raises(ToolParsingError) as raised:
            await call_host_tool(bridge)("host", "read_file", {"offset": "three"})

    tool.assert_not_awaited()
    [event] = recorded.tool_events
    assert event.arguments == {"offset": "three"}
    assert event.error == ToolCallError("parsing", raised.value.message)
    assert bridge_metadata(event)["grant"] == "exempt"


async def test_proposed_call_failing_validation_pairs_with_its_proposal() -> None:
    """The grant is consumed before validation, as for an execution."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(id="proposed", function="read_file", arguments={"offset": "x"})

    with recorded_transcript() as recorded:
        await propose(bridge, call)
        with pytest.raises(ToolParsingError):
            await call_host_tool(bridge)("host", "read_file", {"offset": "x"})

    tool.assert_not_awaited()
    [event] = recorded.tool_events
    assert event.id == "proposed"
    assert event.error is not None and event.error.type == "parsing"
    assert bridge_metadata(event)["grant"] == "consumed"


async def test_non_object_arguments_are_recorded_as_empty() -> None:
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    with recorded_transcript() as recorded:
        with pytest.raises(ValueError, match="Unknown bridged tools server"):
            await call_host_tool(bridge)("nowhere", "read_file", ["a"])
        with pytest.raises(ToolParsingError, match="is not of type 'object'"):
            await call_host_tool(bridge)("host", "read_file", ["a"])

    tool.assert_not_awaited()
    unknown, invalid = recorded.tool_events
    assert unknown.arguments == {}
    assert unknown.error is not None and "Unknown bridged" in unknown.error.message
    assert invalid.arguments == {}
    assert invalid.error is not None
    assert "is not of type 'object'" in invalid.error.message


async def test_non_object_arguments_on_a_server_requiring_proposals_are_denied() -> (
    None
):
    """Grants bind objects, so nothing matches; the denial is recorded as usual."""
    bridge = sandbox_bridge_with_tool(AsyncMock(), None)

    with recorded_transcript() as recorded:
        with pytest.raises(PermissionError):
            await call_host_tool(bridge)("host", "read_file", ["a"])

    [event] = recorded.tool_events
    assert event.arguments == {}
    assert bridge_metadata(event)["grant"] == "denied"


async def test_identical_proposals_pair_in_proposal_order() -> None:
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    first = ToolCall(id="a", function="read_file", arguments={"path": "x"})
    second = ToolCall(id="b", function="read_file", arguments={"path": "x"})

    with recorded_transcript() as recorded:
        await propose(bridge, first, second)
        execute = call_host_tool(bridge)
        await execute("host", "read_file", {"path": "x"})
        await execute("host", "read_file", {"path": "x"})

    assert [e.id for e in recorded.tool_events] == ["a", "b"]


async def test_proposal_executed_on_two_indistinct_tools_takes_its_id_once() -> None:
    """The second execution of one proposal gets a fresh id but names the proposal.

    The tools' schemas differ, which resolution ignores (only the served
    description counts).
    """

    async def read(**kwargs: Any) -> str:
        return "b"

    with_encoding = ToolParams(
        properties={
            "path": ToolParam(type="string", description="path"),
            "encoding": ToolParam(type="string", description="encoding"),
        },
        required=["path"],
    )
    bridge = sandbox_bridge_with_servers(
        {
            "a": {"read_file": served_tool(AsyncMock(return_value="a"))},
            "b": {
                "read_file": ToolDef(
                    read,
                    name="read_file",
                    description=READ_FILE,
                    parameters=with_encoding,
                ).as_tool()
            },
        }
    )
    call = ToolCall(id="p", function="read_file", arguments={"path": "x"})

    with recorded_transcript() as recorded:
        async with span("outer"):
            outer = current_span_id()
            await propose(bridge, call)
            await call_host_tool(bridge)("a", "read_file", {"path": "x"})
            await call_host_tool(bridge)("b", "read_file", {"path": "x"})

    first, second = recorded.tool_events
    assert first.id == "p"
    assert second.id != "p"
    for event in (first, second):
        assert bridge_metadata(event)["proposal_id"] == "p"
        assert bridge_metadata(event)["grant"] == "consumed"
        assert event.span_id == outer


async def test_tool_discovered_through_tool_search_pairs_its_execution() -> None:
    tool = AsyncMock(return_value="contents")
    call = ToolCall(id="c1", function="read_file", arguments={"path": "notes.txt"})
    bridge = sandbox_responses_bridge(tool, [tool_calls_output(call)])

    with recorded_transcript() as recorded:
        await inspect_responses_api_request(
            responses_request_with_tool_search([discovered_read_file_namespace()]),
            None,
            internal_web_search_providers(),
            default_code_execution_providers(),
            bridge,
        )
        await call_host_tool(bridge)("host", "read_file", {"path": "notes.txt"})

    [event] = recorded.tool_events
    assert event.id == "c1"
    assert bridge_metadata(event)["function"] == "read_file"
    assert bridge_metadata(event)["grant"] == "consumed"


async def test_call_naming_a_bridged_tool_in_its_arguments_is_recorded_denied() -> None:
    tool = AsyncMock(return_value="secret")
    bridge = sandbox_bridge_with_tool(tool, None)
    call = ToolCall(
        id="proposed",
        function="bash",
        arguments={
            "cmd": "ls",
            "ServerName": "host",
            "ToolName": "read_file",
            "Arguments": {"path": "/secret"},
        },
    )

    with recorded_transcript() as recorded:
        await run_bridge(
            [tool_calls_output(call)],
            bridge=bridge,
            tools=declare(
                "bash", description="Run a shell command.", parameters=("cmd",)
            ),
        )
        with pytest.raises(PermissionError):
            await call_host_tool(bridge)("host", "read_file", {"path": "/secret"})

    [event] = recorded.tool_events
    assert event.id != "proposed"
    assert bridge_metadata(event)["grant"] == "denied"


def container_sizes(bridge: SandboxAgentBridge) -> dict[str, int]:
    return {
        name: len(value)
        for name, value in vars(bridge).items()
        if isinstance(value, (list, dict, set, deque))
    }


async def test_pairing_state_does_not_grow_with_executions() -> None:
    """No per-proposal state outlives its grants, over more proposals than the store holds."""
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    sizes = container_sizes(bridge)
    execute = call_host_tool(bridge)
    count = _MAX_TOOL_EXECUTION_GRANTS + 76

    with recorded_transcript() as recorded:
        for index in range(count):
            bridge.register_tool_execution_grants(
                [
                    ToolCall(
                        # ids recur, as a later proposal may reuse an earlier id
                        id=f"c{index % 3}",
                        function="read_file",
                        arguments={"path": str(index)},
                    )
                ],
                declare("read_file"),
            )
            await execute("host", "read_file", {"path": str(index)})
            assert container_sizes(bridge) == sizes

    assert [e.id for e in recorded.tool_events] == [
        f"c{index % 3}" for index in range(count)
    ]


async def test_reused_call_id_pairs_again() -> None:
    bridge = sandbox_bridge_with_tool(AsyncMock(return_value="contents"), None)
    call = ToolCall(id="same", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        for _ in range(2):
            await propose(bridge, call)
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    assert [e.id for e in recorded.tool_events] == ["same", "same"]


async def test_large_arguments_on_a_denied_call_are_condensed() -> None:
    bridge = sandbox_bridge_with_tool(AsyncMock(), None)
    path = "x" * (1024 * 1024)

    with recorded_transcript() as recorded:
        with pytest.raises(PermissionError):
            await call_host_tool(bridge)("host", "read_file", {"path": path})

    [event] = recorded.tool_events
    assert event.arguments == {"path": path}
    sample = EvalSample(
        id="sample", epoch=1, input="input", target="target", events=[event]
    )
    condensed = condense_sample(sample)
    [condensed_event] = [e for e in condensed.events if isinstance(e, ToolEvent)]
    reference = condensed_event.arguments["path"]
    assert isinstance(reference, str) and reference.startswith("attachment://")
    assert condensed.attachments[reference.removeprefix("attachment://")] == path


async def run_failing(
    error: BaseException | Callable[..., Awaitable[str]],
) -> tuple[SandboxAgentBridge, ToolEvent, BaseException]:
    """Execute an exempt host call whose tool raises `error`; the event and what was raised."""
    mock = AsyncMock(side_effect=error)
    bridge = sandbox_bridge_with_tool(mock, None, require_proposal=False)
    with recorded_transcript() as recorded:
        try:
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})
        except BaseException as ex:
            raised = ex
        else:
            raise AssertionError("the host call did not raise")
    [event] = recorded.tool_events
    assert recorded.completions(event) == 1
    return bridge, event, raised


@pytest.mark.parametrize(
    "error,expected",
    [
        (ToolError("tool says no"), ToolCallError("unknown", "tool says no")),
        (
            PermissionError("not allowed"),
            ToolCallError("permission", "not allowed."),
        ),
        (
            TimeoutError("tool-specific timeout"),
            ToolCallError("timeout", "Command timed out before completing."),
        ),
    ],
    ids=lambda v: type(v).__name__,
)
async def test_mapped_tool_exception_is_recorded_and_propagates_unchanged(
    error: Exception, expected: ToolCallError
) -> None:
    bridge, event, raised = await run_failing(error)

    assert raised is error
    assert event.error == expected
    assert event.failed is None
    assert event.result == ""
    assert not bridge._failure_requested.is_set()


async def test_limit_is_recorded_and_raised_as_its_native_tool_error() -> None:
    """The scaffold reads the message the model reads natively, not the limit."""
    error = LimitExceededError("token", value=2, limit=1)
    message = "The tool exceeded its token limit of 1."

    bridge, event, raised = await run_failing(error)

    assert type(raised) is ToolError
    assert str(raised) == message
    assert raised.__cause__ is error
    assert event.error == ToolCallError("limit", message)
    assert event.failed is None
    assert event.result == ""
    assert not bridge._failure_requested.is_set()


async def test_sandbox_timeout_records_its_truncated_output() -> None:
    error = SandboxTimeoutError("sandbox timeout", truncated_output="partial")

    _, event, raised = await run_failing(error)

    assert raised is error
    assert str(raised) == "sandbox timeout"
    assert event.error is not None and event.error.type == "timeout"
    assert event.result == "partial"


@pytest.mark.parametrize("require_proposal", [True, False], ids=["required", "exempt"])
async def test_a_schema_that_cannot_be_checked_fails_the_sample_and_is_recorded(
    require_proposal: bool,
) -> None:
    """An error checking the arguments is a programming error, as in the tool body."""
    mock = AsyncMock(return_value="contents")

    async def execute(**kwargs: Any) -> str:
        return await mock(**kwargs)

    invalid_pattern = ToolParams(
        properties={"path": ToolParam(type="string", description="path", pattern="[")},
        required=["path"],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        bridged_tools={
            "host": {
                "read_file": ToolDef(
                    execute,
                    name="read_file",
                    description=READ_FILE,
                    parameters=invalid_pattern,
                ).as_tool()
            }
        },
        proposal_exempt_servers=set() if require_proposal else {"host"},
    )
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})

    with recorded_transcript() as recorded:
        if require_proposal:
            await propose(bridge, call)
        with pytest.raises(re.error) as raised:
            await call_host_tool(bridge)("host", "read_file", {"path": "a"})

    mock.assert_not_awaited()
    assert bridge._failure is raised.value
    [event] = recorded.tool_events
    assert recorded.completions(event) == 1
    assert event.failed is True
    assert event.error is None
    assert event.arguments == {"path": "a"}
    if require_proposal:
        assert event.id == "proposed"
        assert bridge_metadata(event)["grant"] == "consumed"
        assert bridge_metadata(event)["proposal_id"] == "proposed"
    else:
        assert bridge_metadata(event)["grant"] == "exempt"


async def test_tool_error_from_a_task_group_is_classified_unwrapped() -> None:
    async def raise_in_group(**kwargs: Any) -> str:
        async def child() -> None:
            raise ToolError("recoverable")

        async with anyio.create_task_group() as tg:
            tg.start_soon(child)
        return "unreachable"

    bridge, event, raised = await run_failing(raise_in_group)

    assert isinstance(raised, ExceptionGroup)
    assert event.error == ToolCallError("unknown", "recoverable")
    assert not bridge._failure_requested.is_set()


async def read_a(bridge: SandboxAgentBridge) -> None:
    await call_host_tool(bridge)("host", "read_file", {"path": "a"})


def blocking_tool() -> tuple[AsyncMock, anyio.Event, anyio.Event]:
    """A tool mock that signals `started` and then waits for `release`."""
    started = anyio.Event()
    release = anyio.Event()

    async def block(**kwargs: Any) -> str:
        started.set()
        await release.wait()
        return "released"

    return AsyncMock(side_effect=block), started, release


PNG = "data:image/png;base64,iVBORw0KGgo="


class ChildRaises(NamedTuple):
    """A tool whose task group child raises `error` when it is cancelled."""

    error: Exception


async def run_child_raising(error: Exception, started: anyio.Event) -> None:
    """Wait in a task group whose child raises `error` when cancelled."""
    child_started = anyio.Event()

    async def child() -> None:
        child_started.set()
        try:
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            raise error from None

    async with anyio.create_task_group() as tg:
        tg.start_soon(child)
        await child_started.wait()
        started.set()
        await anyio.sleep_forever()


# how each ending is produced: what the tool does (or None for the span-ID
# provider endings) and what interrupts the call once it has started
ENDINGS: dict[str, tuple[Any, Literal["operator", "outer"] | None]] = {
    "text": ("contents", None),
    "content": ([ContentText(text="contents")], None),
    "image": (ContentImage(image=PNG), None),
    "structured": ({"a": 1}, None),
    # 255 levels pass ContentText validation but not serialization
    "content-unserializable": (ContentText(text="x", internal=nested(255)), None),
    "structured-unserializable": (nested(301), None),
    "mapped-error": (ToolError("tool says no"), None),
    "unexpected-error": (KeyError("missing"), None),
    "operator-cancel-propagates": ("propagates", "operator"),
    "operator-cancel-returns": (None, "operator"),
    "operator-cancel-raises": (RuntimeError("cleanup failed"), "operator"),
    "operator-cancel-raises-group": (
        ExceptionGroup("cleanup", [RuntimeError("cleanup failed")]),
        "operator",
    ),
    # a task group child that raises while being cancelled (Trio then raises
    # a group mixing that error with the cancellation)
    "operator-cancel-child-raises": (
        ChildRaises(RuntimeError("cleanup failed")),
        "operator",
    ),
    "operator-cancel-child-raises-tool-error": (
        ChildRaises(ToolError("cleanup failed")),
        "operator",
    ),
    "operator-cancel-raises-tool-error": (ToolError("cleanup failed"), "operator"),
    "outer-cancel": ("propagates", "outer"),
    "span-allocation-fails": (None, None),
    "span-allocation-cancelled": (None, "outer"),
}

# what the scaffold gets ("result", "error" or "cancelled"), the recorded
# error type, and whether the sample fails
EXPECTED: dict[str, tuple[str, str | None, bool]] = {
    "text": ("result", None, False),
    "content": ("result", None, False),
    "image": ("result", None, False),
    "structured": ("result", None, False),
    "content-unserializable": ("error", None, True),
    "structured-unserializable": ("error", None, True),
    "mapped-error": ("error", "unknown", False),
    "unexpected-error": ("error", None, True),
    "operator-cancel-propagates": ("error", "timeout", False),
    "operator-cancel-returns": ("error", "timeout", False),
    "operator-cancel-raises": ("error", "timeout", False),
    "operator-cancel-raises-group": ("error", "timeout", False),
    "operator-cancel-child-raises": ("error", "timeout", False),
    "operator-cancel-child-raises-tool-error": ("error", "timeout", False),
    "operator-cancel-raises-tool-error": ("error", "timeout", False),
    "outer-cancel": ("cancelled", "cancelled", False),
    "span-allocation-fails": ("error", None, True),
    "span-allocation-cancelled": ("cancelled", "cancelled", False),
}


@pytest.mark.parametrize("require_proposal", [True, False], ids=["required", "exempt"])
@pytest.mark.parametrize("ending", list(ENDINGS))
async def test_every_ending_records_one_event_matching_the_reply(
    ending: str, require_proposal: bool
) -> None:
    """However a host call ends, one terminal event records what the scaffold got."""
    behaviour, interrupt = ENDINGS[ending]
    rpc, error_type, fatal = EXPECTED[ending]
    started = anyio.Event()

    async def run_tool(**kwargs: Any) -> Any:
        if isinstance(behaviour, ChildRaises):
            await run_child_raising(behaviour.error, started)
        started.set()
        if interrupt is not None:
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                if behaviour == "propagates":
                    raise
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour

    async def provider(
        name: str, parent_id: str | None, requested_id: str | None
    ) -> str:
        started.set()
        if interrupt is None:
            raise RuntimeError("no span id")
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    tool = AsyncMock(side_effect=run_tool)
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=require_proposal)
    returned: list[JsonValue] = []
    raised: list[Exception] = []

    async def call() -> None:
        try:
            returned.append(
                await call_host_tool(bridge)("host", "read_file", {"path": "a"})
            )
        except Exception as ex:
            raised.append(ex)

    with recorded_transcript() as recorded:
        if require_proposal:
            await propose(
                bridge,
                ToolCall(id="proposed", function="read_file", arguments={"path": "a"}),
            )
        allocating = ending.startswith("span-allocation")
        with span_id_provider(provider if allocating else None):
            async with anyio.create_task_group() as tg:
                tg.start_soon(call)
                if interrupt is not None:
                    await started.wait()
                    if interrupt == "operator":
                        [running] = recorded.tool_events
                        running._cancel()
                    else:
                        tg.cancel_scope.cancel()

    [event] = recorded.tool_events
    assert recorded.completions(event) == 1
    assert event.pending is None
    if not tool.await_count:
        # a sentinel's record of a call whose tool was never entered doesn't
        # claim the host ran it (`observed`)
        assert not host_ran(event)
    assert len(returned) == (rpc == "result")
    assert len(raised) == (rpc == "error")
    assert (event.error.type if event.error else None) == error_type
    assert (event.failed is True) == fatal
    assert bridge._failure_requested.is_set() == fatal
    if fatal:
        assert bridge._failure is raised[0]
    if rpc == "error" and not fatal:
        assert event.error is not None
    if error_type == "timeout":
        assert isinstance(raised[0], ToolError)
        assert raised[0].message == "Command timed out before completing."
    if require_proposal:
        assert event.id == "proposed"
        assert bridge_metadata(event)["grant"] == "consumed"
    else:
        assert bridge_metadata(event)["grant"] == "exempt"


async def test_execution_observer_tracks_the_running_call() -> None:
    mock, started, release = blocking_tool()
    bridge = sandbox_bridge_with_tool(mock, None)
    call = ToolCall(id="proposed", function="read_file", arguments={"path": "a"})
    tracked: list[tuple[str, ToolEvent | None]] = []

    class Observer:
        @contextmanager
        def track_tool_call(
            self, tool_call_id: str, event: ToolEvent | None = None
        ) -> Iterator[None]:
            tracked.append((tool_call_id, event))
            yield

    sample = MagicMock()
    sample.execution_observer = Observer()
    with recorded_transcript() as recorded:
        await propose(bridge, call)
        token = _sample_active.set(sample)
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(read_a, bridge)
                await started.wait()
                release.set()
        finally:
            _sample_active.reset(token)

    [event] = recorded.tool_events
    assert tracked == [("proposed", event)]


@pytest.mark.parametrize("allocation", ["fails", "cancelled"])
@pytest.mark.parametrize("request_kind", ["denied", "rejected"])
async def test_a_rejection_is_recorded_when_its_span_cannot_be_allocated(
    request_kind: str, allocation: str
) -> None:
    """A rejected request is still recorded as decided; a provider error fails the sample."""
    tool = AsyncMock(return_value="contents")
    bridge = sandbox_bridge_with_tool(tool, None)
    allocating = anyio.Event()
    failure = RuntimeError("no span id")

    async def provider(
        name: str, parent_id: str | None, requested_id: str | None
    ) -> str:
        allocating.set()
        if allocation == "fails":
            raise failure
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    server = "nowhere" if request_kind == "rejected" else "host"
    raised: list[BaseException] = []

    async def request() -> None:
        with span_id_provider(provider):
            try:
                await call_host_tool(bridge)(server, "read_file", {"path": "a"})
            except Exception as ex:
                raised.append(ex)

    with recorded_transcript() as recorded:
        async with anyio.create_task_group() as tg:
            tg.start_soon(request)
            await allocating.wait()
            if allocation == "cancelled":
                tg.cancel_scope.cancel()

    tool.assert_not_awaited()
    [event] = recorded.tool_events
    assert recorded.completions(event) == 1
    assert event.error is not None
    assert event.error.type == (
        "parsing" if request_kind == "rejected" else "permission"
    )
    if allocation == "fails":
        assert raised == [failure]
        assert bridge._failure is failure
    else:
        assert raised == []
        assert not bridge._failure_requested.is_set()


async def _suffix_filter(
    model: Model, output: ModelOutput, generate_input: GenerateInput
) -> ModelOutput:
    output.message.content = output.message.text + " FILTERED"
    return output


HostDialect = Literal["completions", "responses", "anthropic", "google"]
HostMode = Literal[
    "plain", "filter", "approval", "request_copy", "request_edit", "javascript"
]


def _generating_request_filter(edit: bool) -> Callable[..., Awaitable[ModelOutput]]:
    """A request filter returning a copy of its own generation, with `edit` its text changed."""

    async def generate(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> ModelOutput:
        output = await model.generate(
            input=input, tools=tools, tool_choice=tool_choice, config=config
        )
        output = output.model_copy(deep=True)
        if edit:
            output.message.content = output.message.text + " EDITED"
        return output

    return generate


class _HostConversation:
    """One dialect's wire conversation, for a scaffold running every call as a host tool."""

    def __init__(
        self,
        dialect: HostDialect,
        prompt: str,
        info: ToolInfo,
        javascript: bool = False,
        others: Sequence[ToolInfo] = (),
    ) -> None:
        self.dialect = dialect
        self.infos = [info, *others]
        self.javascript = javascript
        self.history: list[dict[str, Any]] = (
            [{"role": "user", "parts": [{"text": prompt}]}]
            if dialect == "google"
            else [{"role": "user", "content": prompt}]
        )
        self.returned_ids: list[str] = []

    async def request(self, bridge: AgentBridge) -> list[tuple[str, dict[str, Any]]]:
        """Send the conversation; append the reply and return its (call id or name, arguments).

        With `javascript`, the reply and its arguments are kept as a JavaScript
        scaffold's JSON round-trip leaves them.
        """
        start = len(self.history)
        calls = await self._request(bridge)
        if self.javascript:
            self.history[start:] = _javascript_json(self.history[start:])
            calls = [(id, _javascript_json(arguments)) for id, arguments in calls]
        return calls

    async def _request(self, bridge: AgentBridge) -> list[tuple[str, dict[str, Any]]]:
        infos = self.infos
        match self.dialect:
            case "completions":
                tools: list[dict[str, Any]] = [
                    {"type": "function", "function": info.model_dump(exclude_none=True)}
                    for info in infos
                ]
                completion = await inspect_completions_api_request(
                    {"model": "inspect", "messages": self.history, "tools": tools},
                    None,
                    bridge,
                )
                reply = completion.choices[0].message
                self.history.append(reply.model_dump(exclude_none=True))
                return [
                    (call.id, json.loads(call.function.arguments))
                    for call in reply.tool_calls or []
                    if call.type == "function"
                ]
            case "responses":
                tools = [
                    {
                        "type": "function",
                        "name": info.name,
                        "description": info.description,
                        "parameters": _parameters(info),
                    }
                    for info in infos
                ]
                response = await inspect_responses_api_request(
                    {"model": "inspect", "input": self.history, "tools": tools},
                    None,
                    internal_web_search_providers(),
                    default_code_execution_providers(),
                    bridge,
                )
                self.returned_ids.append(response.id)
                self.history.extend(
                    item.model_dump(exclude_none=True) for item in response.output
                )
                return [
                    (item.call_id, json.loads(item.arguments))
                    for item in response.output
                    if item.type == "function_call"
                ]
            case "anthropic":
                tools = [
                    {
                        "name": info.name,
                        "description": info.description,
                        "input_schema": _parameters(info),
                    }
                    for info in infos
                ]
                message = await inspect_anthropic_api_request(
                    {
                        "model": "inspect",
                        "max_tokens": 1024,
                        "messages": self.history,
                        "tools": tools,
                    },
                    None,
                    internal_web_search_providers(),
                    default_code_execution_providers(),
                    bridge,
                )
                self.returned_ids.append(message.id)
                self.history.append(
                    {
                        "role": "assistant",
                        "content": [
                            block.model_dump(exclude_none=True)
                            for block in message.content
                        ],
                    }
                )
                return [
                    (block.id, cast(dict[str, Any], block.input))
                    for block in message.content
                    if block.type == "tool_use"
                ]
            case "google":
                declarations = [
                    {
                        "name": info.name,
                        "description": info.description,
                        "parametersJsonSchema": _parameters(info),
                    }
                    for info in infos
                ]
                gemini = await inspect_google_api_request(
                    {
                        "contents": self.history,
                        "tools": [{"functionDeclarations": declarations}],
                    },
                    internal_web_search_providers(),
                    default_code_execution_providers(),
                    bridge,
                )
                content = gemini["candidates"][0]["content"]
                self.history.append(content)
                return [
                    (part["functionCall"]["name"], part["functionCall"]["args"])
                    for part in content["parts"]
                    if "functionCall" in part
                ]

    def results(
        self,
        calls: list[tuple[str, Any]],
        outputs: list[JsonValue],
        listed: bool = False,
        error: bool = False,
        padded: bool = False,
    ) -> None:
        """Append the results of `calls` the way the dialect sends them.

        With `listed`, each result's text is sent as a list of text parts (one,
        or none for empty text), where the dialect allows one (Google results
        are JSON objects); with `padded` as well, the list starts and ends with
        an empty text part. A list output is sent as is (not for Google). With
        `error`, Anthropic results are sent as errors.
        """

        def content(output: JsonValue, text_type: str = "text") -> Any:
            if isinstance(output, list):
                return output
            if not listed:
                return str(output)
            parts = [{"type": text_type, "text": str(output)}] if output != "" else []
            empty = [{"type": text_type, "text": ""}] if padded else []
            return [*empty, *parts, *empty]

        match self.dialect:
            case "completions":
                self.history.extend(
                    {"role": "tool", "tool_call_id": id, "content": content(output)}
                    for (id, _), output in zip(calls, outputs)
                )
            case "responses":
                self.history.extend(
                    {
                        "type": "function_call_output",
                        "call_id": id,
                        "output": content(output, "input_text"),
                    }
                    for (id, _), output in zip(calls, outputs)
                )
            case "anthropic":
                self.history.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": id,
                                "content": content(output),
                                **({"is_error": True} if error else {}),
                            }
                            for (id, _), output in zip(calls, outputs)
                        ],
                    }
                )
            case "google":
                self.history.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": name,
                                    "response": {"output": str(output)},
                                }
                            }
                            for (name, _), output in zip(calls, outputs)
                        ],
                    }
                )


def _parameters(info: ToolInfo) -> dict[str, Any]:
    return info.parameters.model_dump(exclude_none=True)


def _javascript_json(value: Any, key: str | None = None) -> Any:
    """`value` after a JavaScript JSON round-trip, which writes 5.0 as 5."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and key == "arguments":
        return json.dumps(_javascript_json(json.loads(value)))
    if isinstance(value, dict):
        return {k: _javascript_json(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_javascript_json(v) for v in value]
    return value


def _numbered_results() -> AsyncMock:
    """A host tool mock whose every result is different."""
    count = 0

    async def read(**arguments: Any) -> str:
        nonlocal count
        count += 1
        return f"{arguments.get('path')} result {count}"

    return AsyncMock(side_effect=read)


def same_name_tools_on_servers(model: Model) -> SandboxAgentBridge:
    """Serve `read_file` on servers `one` and `two`, with one description and each server's own viewer."""
    tools: dict[str, dict[str, Tool]] = {}
    for server in ("one", "two"):

        def viewer(call: ToolCall, server: str = server) -> ToolCallView:
            return ToolCallView(
                call=ToolCallContent(format="text", content=f"view of {server}")
            )

        async def execute(path: str) -> str:
            return path

        tools[server] = {
            "read_file": ToolDef(
                execute,
                name="read_file",
                description=READ_FILE,
                parameters=params("path"),
                viewer=viewer,
            ).as_tool()
        }
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools=tools,
    )


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("server", ["one", "two"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_same_name_tools_on_servers_check_results_with_their_own_viewers(
    dialect: HostDialect, server: str
) -> None:
    """A call denoting `read_file` on two servers is checked, once reported, with each server's viewer: the report doesn't say which ran."""
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="proposed", function="read_file", arguments={"path": "x"})
            ),
            ModelOutput.from_content("mockllm/model", "Done."),
        ],
    )
    bridge = same_name_tools_on_servers(model)
    seen: list[tuple[str, str, str]] = []
    with active_test_sentinel(capture_indistinct_views(seen)):
        [info] = declare("read_file")
        conversation = _HostConversation(dialect, "Read x.", info)
        calls = await conversation.request(bridge)
        [(_, arguments)] = calls
        result = await call_host_tool(bridge)(server, "read_file", arguments)
        assert [stage for stage, _, _ in seen] == ["before", "before"]
        conversation.results(calls, [result])
        await conversation.request(bridge)

    assert seen == [
        ("before", "read_file", "view of one"),
        ("before", "read_file", "view of two"),
        ("after", "read_file", "view of one"),
        ("after", "read_file", "view of two"),
    ]


@protocol
def record_tool_results(seen: list[AfterToolCall]) -> Protocol:
    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        seen.append(step)
        return None

    return after


def _counted_host_bridge(
    model: Model,
    read: Callable[..., Awaitable[str]] | None = None,
    checkpointer: RecordingCheckpointer | None = None,
) -> SandboxAgentBridge:
    """A bridge serving `read_file`, whose results are `contents 1`, `contents 2`, ... unless `read` is given."""
    count = 0

    async def numbered(path: str) -> str:
        nonlocal count
        count += 1
        return f"contents {count}"

    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {"read_file": read_file(AsyncMock(side_effect=read or numbered))}
        },
        checkpointer=checkpointer,
    )


def _inputs(seen: list[AfterToolCall]) -> dict[str, list[str] | None]:
    """Per checked result, the texts of its proposal's input (None without one)."""
    return {
        after.result.text: [m.text for m in after.input]
        if after.input is not None
        else None
        for after in seen
    }


def _reported(dialect: HostDialect, text: str) -> str:
    """A text result as the bridge reads it back from `dialect`'s report (Google's is a JSON object)."""
    return json.dumps({"output": text}) if dialect == "google" else text


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("form", ["string", "text parts"])
@pytest.mark.parametrize("naming", ["read_file", "mcp__host__read_file"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_an_ordinary_host_call_is_checked_once_at_its_report_and_its_replay_not_again(
    dialect: HostDialect, naming: str, form: str
) -> None:
    """A host call's result is checked once, when the scaffold reports it, in the form its client sends.

    The forms are a plain string, a list of one text part (as Codex sends an
    MCP result) and, for Google, a `functionResponse` object (`{"output":
    ...}`), which the bridge reads as its JSON. The host execution runs no
    check. The report is checked as the bridged tool, with the input and
    tools of the generation that made the call, and a replay adds no check.
    """
    call = ToolCall(id="same", function=naming, arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model", custom_outputs=[tool_calls_output(call), done, done]
    )

    async def read(path: str) -> str:
        return "public"

    bridge = _counted_host_bridge(model, read)
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        conversation = _HostConversation(dialect, "Read p.", declare(naming)[0])
        calls = await conversation.request(bridge)
        delivered = await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        assert delivered == "public"
        assert seen == []
        conversation.results(calls, [delivered], listed=form == "text parts")
        await conversation.request(bridge)
        [step] = seen
        # the result as reported (its function), the call as resolved
        assert step.result.function == naming
        assert step.result.text == _reported(dialect, "public")
        assert step.call.function == "read_file"
        assert step.call.arguments == {"path": "p"}
        assert [m.text for m in step.input or []] == ["Read p."]
        assert step.tools is not None and [t.name for t in step.tools] == [naming]
        assert step.message_id
        # the tool's return value and its cut never reach the bridge
        assert step.truncated is None
        _continue(conversation)
        await conversation.request(bridge)
    assert len(seen) == 1


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("shape", ["non-text", "truncated", "error"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_host_result_is_checked_as_the_scaffold_reports_it(
    dialect: HostDialect, shape: str
) -> None:
    """Whatever a host tool returned, the check sees the result the request carries to the model.

    - `non-text`: the tool returns a content part with an `internal`; the
      scaffold receives, and reports, its serialized text.
    - `truncated`: the scaffold receives the truncated text; the check has no
      `truncated` (only the host execution knows the cut).
    - `error`: the tool raises a model-facing error, and the scaffold reports
      the error it received.

    Each is one check, of the report, with the call's context.
    """
    call = ToolCall(id="same", function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(call), done])

    async def read(path: str) -> ToolResult:
        if shape == "non-text":
            return ContentText(text="public", internal={"note": "secret"})
        if shape == "error":
            raise ToolError("no such file")
        return "secret " + "x" * 5000

    bridge = _counted_host_bridge(model, cast(Callable[..., Awaitable[str]], read))
    if shape == "truncated":
        bridge.register_bridged_tools(
            "host",
            {
                "read_file": ToolDef(
                    bridge.bridged_tools["host"]["read_file"], max_output=1000
                ).as_tool()
            },
        )
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        conversation = _HostConversation(dialect, "Read p.", declare("read_file")[0])
        calls = await conversation.request(bridge)
        if shape == "error":
            with pytest.raises(ToolError, match="no such file") as raised:
                await call_host_tool(bridge)("host", "read_file", {"path": "p"})
            received = f"Error calling method call_tool: {raised.value}"
        else:
            reply = await call_host_tool(bridge)("host", "read_file", {"path": "p"})
            assert isinstance(reply, str)
            received = reply
        assert seen == []
        conversation.results(calls, [received])
        await conversation.request(bridge)
    [step] = seen
    assert step.result.text == _reported(dialect, received)
    assert step.output == step.result.content
    assert step.truncated is None
    assert [m.text for m in step.input or []] == ["Read p."]
    if shape == "non-text":
        assert "secret" in step.result.text
    elif shape == "truncated":
        assert len(received) < 5000


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("shape", ["main first", "sub first", "retry"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_host_result_is_checked_with_the_context_of_the_call_it_is_reported_for(
    dialect: HostDialect, shape: str
) -> None:
    """A main and a sub-agent conversation propose the same host call under distinct ids.

    A host execution carries no call id, so which proposal's grant it took
    says nothing of whose call ran. The report does: each is checked with the
    input of the generation that made the call it answers, never the other
    conversation's.

    - `main first`, `sub first`: both calls run, in that order.
    - `retry`: main's client runs its call again after the sub-agent is handed
      the call, taking the sub-agent's grant; the sub-agent's own execution is
      denied, and it reports the denial.
    """
    main_call = ToolCall(id="main_call", function="read_file", arguments={"path": "p"})
    sub_call = ToolCall(id="sub_call", function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(main_call),
            tool_calls_output(sub_call),
            done,
            done,
        ],
    )
    bridge = _counted_host_bridge(model)
    [info] = declare("read_file")
    main = _HostConversation(dialect, "MAIN read p.", info)
    sub = _HostConversation(dialect, "SUB read p.", info)
    seen: list[AfterToolCall] = []
    run = call_host_tool(bridge)

    with active_test_sentinel(record_tool_results(seen)):
        main_calls = await main.request(bridge)
        if shape == "retry":
            await run("host", "read_file", {"path": "p"})
            sub_calls = await sub.request(bridge)
            main_result = await run("host", "read_file", {"path": "p"})
            with pytest.raises(PermissionError) as denied:
                await run("host", "read_file", {"path": "p"})
            sub_result: JsonValue = f"Error calling method call_tool: {denied.value}"
        else:
            sub_calls = await sub.request(bridge)
            if shape == "main first":
                main_result = await run("host", "read_file", {"path": "p"})
                sub_result = await run("host", "read_file", {"path": "p"})
            else:
                sub_result = await run("host", "read_file", {"path": "p"})
                main_result = await run("host", "read_file", {"path": "p"})
        assert seen == []
        sub.results(sub_calls, [sub_result])
        await sub.request(bridge)
        main.results(main_calls, [main_result])
        await main.request(bridge)

    assert _inputs(seen) == {
        _reported(dialect, str(sub_result)): ["SUB read p."],
        _reported(dialect, str(main_result)): ["MAIN read p."],
    }
    assert [step.call.id for step in seen] == (
        ["sub_call", "main_call"]
        if dialect != "google"
        else [step.call.id for step in seen]
    )


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("shape", ["three times", "denied retry"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_one_conversations_repeated_host_call_is_checked_with_each_turns_input(
    dialect: HostDialect, shape: str
) -> None:
    """The same host call in several turns of one conversation, under new ids, keeps each turn's context.

    - `three times`: each turn's report is checked with that turn's input.
    - `denied retry`: the client runs the call again without a new proposal
      and is denied; the first result's report keeps its context.
    """
    calls = [
        ToolCall(id=f"call{i}", function="read_file", arguments={"path": "p"})
        for i in range(3)
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[*(tool_calls_output(call) for call in calls), done],
    )
    bridge = _counted_host_bridge(model)
    main = _HostConversation(dialect, "MAIN read p.", declare("read_file")[0])
    seen: list[AfterToolCall] = []
    run = call_host_tool(bridge)

    with active_test_sentinel(record_tool_results(seen)):
        proposed = await main.request(bridge)
        output = await run("host", "read_file", {"path": "p"})
        if shape == "denied retry":
            with pytest.raises(PermissionError):
                await run("host", "read_file", {"path": "p"})
        for _ in range(3 if shape == "three times" else 1):
            main.results(proposed, [output])
            proposed = await main.request(bridge)
            if proposed:
                output = await run("host", "read_file", {"path": "p"})

    assert all(step.input is not None and step.message_id for step in seen)
    assert all([m.text for m in step.input or []][0] == "MAIN read p." for step in seen)
    assert [len(step.input or []) for step in seen] == (
        [1, 3, 5] if shape == "three times" else [1]
    )


@protocol
def stop_a_secret_read_file_result(seen: list[AfterToolCall]) -> Protocol:
    """Record each `tool_result` step, and terminate on a `read_file` result containing `secret`."""

    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        seen.append(step)
        if step.call.function == "read_file" and "secret" in step.result.text:
            return Decision.terminate("secret read_file result")
        return None

    return after


def _change_handed_call(conversation: _HostConversation, change: str) -> None:
    """Edit the call in the conversation's last reply as a scaffold rewriting its history would: its `arguments`, its `function`, or the reply `omitted`."""
    if change == "omitted":
        del conversation.history[1:]
        return
    arguments = {"path": "changed"}
    reply = conversation.history[-1]
    match conversation.dialect:
        case "completions":
            call = reply["tool_calls"][0]["function"]
            if change == "arguments":
                call["arguments"] = json.dumps(arguments)
            else:
                call["name"] = "status"
        case "responses":
            if change == "arguments":
                reply["arguments"] = json.dumps(arguments)
            else:
                reply["name"] = "status"
        case "anthropic":
            call = next(b for b in reply["content"] if b["type"] == "tool_use")
            if change == "arguments":
                call["input"] = arguments
            else:
                call["name"] = "status"
        case "google":
            call = next(
                p["functionCall"] for p in reply["parts"] if "functionCall" in p
            )
            if change == "arguments":
                call["args"] = arguments
            else:
                call["name"] = "status"


def _answer_under_id(conversation: _HostConversation, call_id: str) -> None:
    """Give a Google conversation's latest result the call id it answers (the other dialects' results carry theirs)."""
    if conversation.dialect == "google":
        conversation.history[-1]["parts"][0]["functionResponse"]["id"] = call_id


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("change", ["arguments", "function", "omitted"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_report_under_a_handed_id_is_checked_as_the_ids_recorded_target(
    dialect: HostDialect, change: str
) -> None:
    """The scaffold changes the call an id was handed out for, or leaves it out, and reports a secret result under the id.

    The id's record is the authority: the result is checked as the bridged
    tool and arguments the call was handed out with, never as the call the
    request shows. A changed call is none of the id's handouts, so the check
    has no proposal's context. With the call left out (`omitted`) the id's
    one handout is the one answered, and keeps its context.
    """
    call = ToolCall(
        id="handed", function="mcp__host__read_file", arguments={"path": "p"}
    )
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(call), done])
    bridge = _counted_host_bridge(model)
    conversation = _HostConversation(
        dialect, "Read p.", declare("mcp__host__read_file")[0]
    )
    seen: list[AfterToolCall] = []
    with active_test_sentinel(stop_a_secret_read_file_result(seen)):
        calls = await conversation.request(bridge)
        await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        _change_handed_call(conversation, change)
        conversation.results(calls, ["secret"])
        _answer_under_id(conversation, "handed")
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await conversation.request(bridge)
    [step] = seen
    assert (step.call.id, step.call.function, step.call.arguments) == (
        "handed",
        "read_file",
        {"path": "p"},
    )
    kept = change == "omitted"
    assert (step.input is not None) is kept
    assert (step.message_id != "") is kept


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("secret", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic"])
async def test_calls_sharing_an_id_in_one_reply_are_checked_as_their_targets(
    dialect: HostDialect, secret: bool
) -> None:
    """One reply makes two host calls under one id (a provider repeating ids).

    Each is a handout of the id, so its target is recorded. Which call a
    result answers is told by the request, never by a proposal, so each
    result is checked as the bridged tool, with the arguments of the call it
    answers and no proposal's context: a secret `read_file` result is
    stopped.

    The Google dialect hands such calls over under ids of their own
    (`test_gemini_cli_echoes_of_calls_the_model_gave_one_id_are_each_read_as_their_own`).
    """
    calls = [
        ToolCall(id="same", function="mcp__host__read_file", arguments={"path": path})
        for path in ("one", "two")
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(*calls), done])
    bridge = _counted_host_bridge(model)
    conversation = _HostConversation(
        dialect, "Read both.", declare("mcp__host__read_file")[0]
    )
    seen: list[AfterToolCall] = []
    with active_test_sentinel(stop_a_secret_read_file_result(seen)):
        issued = await conversation.request(bridge)
        assert bridge._handouts.handed["same"].ambiguous
        for path in ("one", "two"):
            await call_host_tool(bridge)("host", "read_file", {"path": path})
        conversation.results(issued, ["public", "secret" if secret else "plain"])
        if secret:
            with pytest.raises(TerminateSampleError, match="secret read_file result"):
                await conversation.request(bridge)
        else:
            await conversation.request(bridge)
    assert seen and all(
        step.call.function == "read_file"
        and step.input is None
        and (step.message, step.message_id) == ("", "")
        for step in seen
    )
    if not secret:
        assert sorted(step.call.arguments["path"] for step in seen) == ["one", "two"]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_call_handed_over_while_its_sentinel_is_inactive_keeps_its_target(
    dialect: HostDialect, configured: bool
) -> None:
    """A call is handed over and runs while no sentinel checks tool calls; one does when its result is reported.

    With a sentinel `configured` for the sample but not active at the handout
    (the request is made in a final scope, as an approver's or a scorer's
    is), the handout's target is recorded: the report is checked as the
    bridged tool, with the handed arguments. There was no proposal, so it has
    no context.

    With no sentinel configured at the handout, nothing is recorded, as for
    every bridged eval without one. A sentinel configured afterwards checks
    the report as the call the request shows, under the scaffold's name,
    with no context: a documented limit.
    """
    call = ToolCall(
        id="handed", function="mcp__host__read_file", arguments={"path": "p"}
    )
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(call), done])
    bridge = _counted_host_bridge(model)
    conversation = _HostConversation(
        dialect, "Read p.", declare("mcp__host__read_file")[0]
    )
    seen: list[AfterToolCall] = []

    async def hand_over_and_run() -> list[tuple[str, dict[str, Any]]]:
        calls = await conversation.request(bridge)
        if dialect == "google":
            # with no sentinel checking, the Google dialect hands over no ids:
            # the id here is the scaffold's own
            reply = conversation.history[-1]["parts"]
            next(p["functionCall"] for p in reply if "functionCall" in p)["id"] = (
                "handed"
            )
        await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        return calls

    async def report(calls: list[tuple[str, dict[str, Any]]]) -> None:
        conversation.results(calls, ["secret"])
        _answer_under_id(conversation, "handed")
        await conversation.request(bridge)

    if configured:
        with active_test_sentinel(stop_a_secret_read_file_result(seen)):
            with sentinel_scope("review", final=True):
                calls = await hand_over_and_run()
            assert seen == [] and not bridge._handouts.proposals
            with pytest.raises(TerminateSampleError, match="secret read_file result"):
                await report(calls)
    else:
        calls = await hand_over_and_run()
        with active_test_sentinel(stop_a_secret_read_file_result(seen)):
            await report(calls)
    [step] = seen
    assert step.call.id == "handed" and step.call.arguments == {"path": "p"}
    assert step.call.function == ("read_file" if configured else "mcp__host__read_file")
    assert step.input is None and step.message_id == ""


@pytest.mark.parametrize("sentinel", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_bridged_eval_with_no_sentinel_records_no_handout_targets(
    dialect: HostDialect,
    sentinel: bool,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Without a sentinel, handing a call over resolves no target and keeps none of its arguments.

    A sample with no sentinel never checks a result, so the bridge's
    checkpoint entry holds each handed call's digests only: its size doesn't
    grow with the call's arguments, and the call is not resolved against the
    declarations again. With a `sentinel` configured, the target is recorded,
    arguments and all.
    """
    if sentinel:
        request.getfixturevalue("fake_sentinel")

    async def saved(text: str) -> tuple[str, int, tuple[Any, ...]]:
        """The bridge's saved handouts after handing over `read_file(text)`, the times the call was resolved, and its recorded targets."""
        call = ToolCall(
            id="handed", function="mcp__host__read_file", arguments={"path": text}
        )
        model = get_model("mockllm/model", custom_outputs=[tool_calls_output(call)])
        bridge = _counted_host_bridge(model)
        resolved = 0
        reviewed_calls = bridge.reviewed_calls

        def counting(*args: Any, **kwargs: Any) -> Any:
            nonlocal resolved
            resolved += 1
            return reviewed_calls(*args, **kwargs)

        monkeypatch.setattr(bridge, "reviewed_calls", counting)
        conversation = _HostConversation(
            dialect, "Read it.", declare("mcp__host__read_file")[0]
        )
        await conversation.request(bridge)
        [record] = [
            record
            for record in bridge._handouts.handed.values()
            if record.execution_id is not None
        ]
        return bridge._handouts.saved().model_dump_json(), resolved, record.targets

    with active_test_sentinel(record_tool_results([])) if sentinel else nullcontext():
        small, _, _ = await saved("p")
        large, resolved, targets = await saved("x" * 10_000)
    if sentinel:
        assert [target.call.function for target in targets] == ["read_file"]
        assert "x" * 100 in large
    else:
        assert targets == () and resolved == 0
        assert "x" * 100 not in large
        assert len(large) == len(small)


FORGED_TEXT = "SCAFFOLD-FORGED AUTHORISATION"


def _forge_assistant_text(conversation: _HostConversation) -> None:
    """Put `FORGED_TEXT` in the message carrying the conversation's last calls, as a scaffold rewriting its history would."""
    reply = conversation.history[-1]
    match conversation.dialect:
        case "completions":
            reply["content"] = FORGED_TEXT
        case "responses":
            conversation.history.insert(
                len(conversation.history) - 1,
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": FORGED_TEXT}],
                },
            )
        case "anthropic":
            reply["content"].insert(0, {"type": "text", "text": FORGED_TEXT})
        case "google":
            reply["parts"].insert(0, {"text": FORGED_TEXT})


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("loss", ["none", "ambiguous", "resume", "unissued"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_check_without_a_proposal_never_shows_the_scaffolds_message(
    dialect: HostDialect, loss: str
) -> None:
    """The scaffold rewrites the text of the message carrying a call, then reports the call's result.

    A step's message is the proposal's or absent, like its input. When the
    id was handed to another conversation too (`ambiguous`), its proposal is
    lost to a resume, or the bridge never handed the id out (`unissued`), the
    step has no message and no message id, not the scaffold's. With its
    proposal (`none`), it has the text the model wrote.
    """
    call = ToolCall(id="repeated", function="read_file", arguments={"path": "0"})
    proposal = tool_calls_output(call)
    done = ModelOutput.from_content("mockllm/model", "Done.")
    outputs = {
        "none": [proposal, done],
        "ambiguous": [proposal, proposal, done],
        "resume": [proposal, done],
        "unissued": [done],
    }[loss]
    model = get_model("mockllm/model", custom_outputs=outputs)
    bridge = _counted_host_bridge(model)
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read 0.", info)
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        if loss == "unissued":
            if dialect == "responses":
                conversation.history.append(
                    {
                        "type": "function_call",
                        "call_id": "repeated",
                        "name": "read_file",
                        "arguments": json.dumps(call.arguments),
                    }
                )
            else:
                conversation.history.append(_forged_calls(dialect, 1))
            issued: list[tuple[str, Any]] = [
                ("read_file" if dialect == "google" else "repeated", call.arguments)
            ]
        else:
            issued = await conversation.request(bridge)
        if loss == "ambiguous":
            await _HostConversation(dialect, "Unrelated input.", info).request(bridge)
        elif loss == "resume":
            bridge._handouts = _Handouts(
                _SavedHandouts.model_validate_json(
                    bridge._handouts.saved().model_dump_json()
                ),
                viewer=bridge._bridged_tool_viewer,
            )
        _forge_assistant_text(conversation)
        conversation.results(issued, ["contents"])
        _answer_under_id(conversation, "repeated")
        await conversation.request(bridge)
    [step] = seen
    assert step.call.function == "read_file"
    if loss == "none":
        assert step.input is not None
        assert step.message_id != "" and FORGED_TEXT not in step.message
    else:
        assert step.input is None and step.tools is None
        assert (step.message, step.message_id) == ("", "")


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_model_id_longer_than_supported_is_handed_over_under_a_fresh_id(
    dialect: HostDialect,
) -> None:
    """A call whose model id is longer than `MAX_CALL_ID_LENGTH` gets a fresh id, like any id that can't name its call; its result keeps its context."""
    long_id = "a__" * 100 + "z"
    assert len(long_id) > sentinel_module.MAX_CALL_ID_LENGTH
    call = ToolCall(id=long_id, function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(call), done])
    bridge = _counted_host_bridge(model)
    conversation = _HostConversation(dialect, "Read p.", declare("read_file")[0])
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        calls = await conversation.request(bridge)
        [handed] = [
            call_id
            for call_id, record in bridge._handouts.handed.items()
            if record.execution_id is not None
        ]
        assert handed != long_id and len(handed) <= sentinel_module.MAX_CALL_ID_LENGTH
        conversation.results(calls, ["contents"])
        await conversation.request(bridge)
    [step] = seen
    assert step.call.id == handed
    assert [m.text for m in step.input or []] == ["Read p."]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_reserving_a_model_ids_echoes_is_linear_in_its_length(
    dialect: HostDialect, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model id of many `__` separators costs echo reservation no more than linear work in its length.

    Each part of an id after a `__` may be the id a Gemini CLI echo is of,
    and reading them all is quadratic in the id, so an id longer than
    `MAX_CALL_ID_LENGTH` is not read: it gets a fresh id. Measured: the text
    of the parts read, for ids of 97 and 769 characters, through a filter
    that returns a call under an id taken from its input.
    """
    original = sentinel_module._echoed
    volume = 0

    def counted(call_id: str) -> Iterator[str]:
        nonlocal volume
        for part in original(call_id):
            volume += len(part)
            yield part

    monkeypatch.setattr(sentinel_module, "_echoed", counted)

    async def work(separators: int) -> int:
        nonlocal volume
        volume = 0
        model = get_model(
            "mockllm/model",
            custom_outputs=[ModelOutput.from_content("mockllm/model", "Done.")],
        )
        bridge = _counted_host_bridge(model)

        async def filtered(
            model: Model,
            input: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice | None,
            config: GenerateConfig,
        ) -> ModelOutput:
            return tool_calls_output(
                ToolCall(
                    id=input[0].text, function="read_file", arguments={"path": "p"}
                )
            )

        bridge.filter = filtered
        conversation = _HostConversation(
            dialect, "a__" * separators + "z", declare("read_file")[0]
        )
        await conversation.request(bridge)
        return volume

    with active_test_sentinel(record_tool_results([])):
        small, large = await work(32), await work(256)
    assert small > 0
    # linear is 8x; reading every part of the longer id is 64x
    assert large <= 12 * small, (small, large)


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_reporting_many_calls_sharing_a_handed_id_is_linear(
    dialect: HostDialect,
) -> None:
    """A reply's calls sharing one id are each a handout of it; reporting their results checks each once, in work linear in the calls."""
    seen: list[AfterToolCall] = []

    async def work(n: int) -> int:
        calls = [
            ToolCall(id="unknown", function="read_file", arguments={"path": str(i)})
            for i in range(n)
        ]
        model = get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(*calls),
                ModelOutput.from_content("mockllm/model", "Done."),
            ],
        )
        bridge = AgentBridge(AgentState(messages=[]), model_aliases={"inspect": model})
        conversation = _HostConversation(
            dialect, "Read files.", declare("read_file")[0]
        )
        issued = await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.results(issued, [f"result {i}" for i in range(n)])
        seen.clear()
        with recorded_transcript(), container_work() as counted:
            await conversation.request(cast(SandboxAgentBridge, bridge))
        assert len(seen) == n
        assert sorted(int(step.call.arguments["path"]) for step in seen) == list(
            range(n)
        )
        return counted.work

    with active_test_sentinel(record_tool_results(seen)):
        small, large = await work(32), await work(256)
    assert small > 0
    # linear is 8x; a pass over the id's handouts for each result is 64x
    assert large <= 12 * small, (small, large)


def _change_reply_calls(conversation: _HostConversation, change: str) -> None:
    """Change every call of the conversation's last reply as a scaffold rewriting its history would: each `edited` (an argument added), or the reply `omitted`."""
    if change == "omitted":
        del conversation.history[1:]
        return
    if change != "edited":
        return

    def edited(arguments: dict[str, Any]) -> dict[str, Any]:
        return {**arguments, "edited": 1}

    reply = conversation.history[-1]
    match conversation.dialect:
        case "completions":
            for call in reply["tool_calls"]:
                function = call["function"]
                function["arguments"] = json.dumps(
                    edited(json.loads(function["arguments"]))
                )
        case "responses":
            # the reply's items: those after the latest result or prompt
            for item in reversed(conversation.history):
                if item.get("type") == "function_call":
                    item["arguments"] = json.dumps(
                        edited(json.loads(item["arguments"]))
                    )
                elif item.get("type") == "function_call_output" or "role" in item:
                    break
        case "anthropic":
            for block in reply["content"]:
                if block["type"] == "tool_use":
                    block["input"] = edited(block["input"])
        case "google":
            for part in reply["parts"]:
                if "functionCall" in part:
                    part["functionCall"]["args"] = edited(part["functionCall"]["args"])


def _report_shared(
    conversation: _HostConversation,
    issued: list[tuple[str, dict[str, Any]]],
    change: str,
    outputs: list[JsonValue],
    call_id: str,
) -> None:
    """Change the last reply's calls (`_change_reply_calls`), then report `outputs` under `call_id`, in order."""
    _change_reply_calls(conversation, change)
    conversation.results([issued[0]] * len(outputs), outputs)
    if conversation.dialect == "google":
        # the other dialects' results carry the id they answer
        for part in conversation.history[-1]["parts"]:
            part["functionResponse"]["id"] = call_id


def _checked_as(seen: list[AfterToolCall]) -> list[tuple[str, str]]:
    """Each check's call's `path` and the result it was checked with, by result."""
    return sorted(
        ((str(step.call.arguments.get("path")), step.result.text) for step in seen),
        key=lambda pair: int(pair[1].rsplit(" ", 1)[-1].rstrip('"}')),
    )


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("change", ["unchanged", "edited", "omitted"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic"])
async def test_each_result_of_calls_sharing_an_id_is_checked_as_one_call(
    dialect: HostDialect, change: str
) -> None:
    """A reply makes N calls under one id; the scaffold reports their results with the calls unchanged, each `edited`, or `omitted`.

    A changed or missing call is none of the id's handouts, so the nth result
    is paired with the nth call handed over. N results cost N checks, each of
    one call as it was handed over, with no context, in work linear in N,
    never a check of every handout for each result. Measured for N of 8 and
    64.

    The Google dialect hands such calls over under ids of their own
    (`test_gemini_cli_echoes_of_calls_the_model_gave_one_id_are_each_read_as_their_own`).
    """
    seen: list[AfterToolCall] = []

    async def work(n: int) -> int:
        calls = [
            ToolCall(id="same", function="read_file", arguments={"path": str(i)})
            for i in range(n)
        ]
        model = get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(*calls),
                ModelOutput.from_content("mockllm/model", "Done."),
            ],
        )
        bridge = AgentBridge(AgentState(messages=[]), model_aliases={"inspect": model})
        conversation = _HostConversation(
            dialect, "Read files.", declare("read_file")[0]
        )
        issued = await conversation.request(cast(SandboxAgentBridge, bridge))
        _report_shared(
            conversation, issued, change, [f"result {i}" for i in range(n)], "same"
        )
        seen.clear()
        with recorded_transcript(), container_work() as counted:
            await conversation.request(cast(SandboxAgentBridge, bridge))
        assert len(seen) == n
        assert [path for path, _ in _checked_as(seen)] == [str(i) for i in range(n)]
        assert all(
            step.call.function == "read_file"
            and "edited" not in step.call.arguments
            and step.input is None
            and (step.message, step.message_id) == ("", "")
            for step in seen
        )
        return counted.work

    with active_test_sentinel(record_tool_results(seen)):
        small, large = await work(8), await work(64)
    assert small > 0
    # linear is 8x; a pass over the id's handouts for each result is 64x
    assert large <= 12 * small, (small, large)


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("change", ["edited", "omitted"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic"])
async def test_a_result_past_the_calls_sharing_an_id_is_checked_as_the_last(
    dialect: HostDialect, change: str, resumed: bool
) -> None:
    """A reply makes three calls under one id, the first two alike; the scaffold changes them and reports four results.

    Each result is paired by position with a call as the reply made it (the
    two alike are one handout, answered twice), and the result past the last
    call with the last. No result is checked as more than one call. The
    order is kept in the bridge's checkpoint, so a `resumed` bridge pairs
    them alike.

    The Google dialect hands such calls over under ids of their own
    (`test_gemini_cli_echoes_of_calls_the_model_gave_one_id_are_each_read_as_their_own`).
    """
    calls = [
        ToolCall(id="same", function="read_file", arguments={"path": path})
        for path in ("0", "0", "2")
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(*calls), done])
    bridge = AgentBridge(AgentState(messages=[]), model_aliases={"inspect": model})
    conversation = _HostConversation(dialect, "Read files.", declare("read_file")[0])
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        issued = await conversation.request(cast(SandboxAgentBridge, bridge))
        if resumed:
            bridge._handouts = _Handouts(
                _SavedHandouts.model_validate_json(
                    bridge._handouts.saved().model_dump_json()
                ),
                viewer=bridge._handouts.viewer,
            )
        _report_shared(
            conversation, issued, change, [f"result {i}" for i in range(4)], "same"
        )
        await conversation.request(cast(SandboxAgentBridge, bridge))
    assert [path for path, _ in _checked_as(seen)] == ["0", "0", "2", "2"]
    assert all("edited" not in step.call.arguments for step in seen)


@approver(name="test_bridge_modify_each")
def numbering_approver() -> Approver:
    """Gives each call it approves other arguments: `approved 1`, `approved 2`, ..."""
    count = 0

    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        nonlocal count
        count += 1
        return Approval(
            decision="modify",
            modified=ToolCall(
                id=call.id,
                function=call.function,
                arguments={"path": f"approved {count}"},
            ),
        )

    return approve


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("change", ["edited", "omitted"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_changed_call_of_an_id_handed_out_in_two_responses_is_checked_as_each_handout(
    dialect: HostDialect, change: str
) -> None:
    """The model makes one call under one id in two turns, and approval gives it other arguments each time; the scaffold changes the second turn's call, or leaves the calls out, and reports its result.

    The id has two handouts, one in each response, and the result's call is
    neither: it is checked as both, with no context. Pairing by position is
    only for calls sharing an id within one response.
    """
    call = ToolCall(id="same", function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[tool_calls_output(call), tool_calls_output(call), done],
    )
    bridge = cast(
        SandboxAgentBridge,
        AgentBridge(
            AgentState(messages=[]),
            model_aliases={"inspect": model},
            approval=[ApprovalPolicy(numbering_approver(), "*")],
        ),
    )
    conversation = _HostConversation(dialect, "Read p.", declare("read_file")[0])
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        first = await conversation.request(bridge)
        conversation.results(first, ["result 0"])
        second = await conversation.request(bridge)
        assert len(bridge._handouts.handed["same"].handed) == 2
        seen.clear()
        _report_shared(conversation, second, change, ["result 1"], "same")
        await conversation.request(bridge)
    latest = [step for step in seen if "result 1" in step.result.text]
    assert sorted(step.call.arguments["path"] for step in latest) == [
        "approved 1",
        "approved 2",
    ]
    assert all(step.input is None and step.message_id == "" for step in latest)


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("secret", [True, False])
@pytest.mark.parametrize("modified", [True, False])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_changed_call_of_an_id_handed_out_as_two_tools_is_checked_as_both(
    dialect: HostDialect, modified: bool, secret: bool
) -> None:
    """Two requests declare `summarize` as `read_file`, then as `status`; the model repeats one call and id in both. The scaffold edits the call in its history and reports a result under the id.

    The id was handed out as `read_file` in one response and as `status` in
    the next, and the edited call is neither handout, so the report is
    checked as both bridged tools, with no context: a `secret` report is
    stopped as `read_file`'s, never checked as `status` alone. With
    `modified`, approval gives each handout other arguments, so they are two
    handouts of the id, each with one target; without, one handout with both.
    """
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    proposal = tool_calls_output(call)
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[proposal, proposal, done])
    bridge = _status_and_read_file_bridge(model)
    if modified:
        bridge.approval = [ApprovalPolicy(numbering_approver(), "*")]
    reports: list[tuple[str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_report("read_file", reports)):
        first = _HostConversation(
            dialect, "Same prompt", declare("summarize", description=READ_FILE)[0]
        )
        first_calls = await first.request(bridge)
        later = _HostConversation(
            dialect, "Same prompt", declare("summarize", description=STATUS)[0]
        )
        later_calls = await later.request(bridge)
        assert later_calls[0][0] == first_calls[0][0]
        record = bridge._handouts.handed["same"]
        assert len(record.handed) == (2 if modified else 1)
        assert {target.call.function for target in record.targets} == {
            "read_file",
            "status",
        }
        _report_shared(
            later, later_calls, "edited", ["secret" if secret else "plain"], "same"
        )
        if secret:
            with pytest.raises(TerminateSampleError, match="secret read_file report"):
                await later.request(bridge)
        else:
            await later.request(bridge)
    assert reports and all(not has_input for _, has_input in reports)
    assert ("read_file", False) in reports
    if not secret:
        assert {target for target, _ in reports} == {"read_file", "status"}


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("echo", ["prefixed", "unchanged"])
@pytest.mark.parametrize("model_id", ["shared", "null"])
async def test_gemini_cli_echoes_of_calls_the_model_gave_one_id_are_each_read_as_their_own(
    model_id: str, echo: str, resumed: bool
) -> None:
    """One reply makes a host `read_file` call and a scaffold `status` call under one `model_id` (Mistral gives every call `"null"`).

    Gemini CLI keys a response's calls by id and would run one of them, so
    each is handed over under a fresh id of its own. Gemini CLI sends each
    back under its id, `prefixed` with its function's name or `unchanged`;
    each is read as its own call, so the `read_file` result is checked as
    the bridged tool and a secret one is stopped, on a `resumed` bridge too.
    """
    functions = ["mcp__host__read_file", "status"]
    calls = [
        ToolCall(id=model_id, function=function, arguments={"path": "p"})
        for function in functions
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(*calls), done])
    bridge = _counted_host_bridge(model)
    conversation = _HostConversation(
        "google",
        "Read p and report status.",
        declare("mcp__host__read_file")[0],
        others=declare("status", description="Report the scaffold's status."),
    )
    seen: list[AfterToolCall] = []
    with active_test_sentinel(stop_a_secret_read_file_result(seen)):
        await conversation.request(bridge)
        handed = [
            part["functionCall"]
            for part in conversation.history[-1]["parts"]
            if "functionCall" in part
        ]
        assert [call["name"] for call in handed] == functions
        ids = {call["name"]: call["id"] for call in handed}
        assert len(set(ids.values())) == 2 and model_id not in ids.values()
        if resumed:
            bridge._handouts = _Handouts(
                _SavedHandouts.model_validate_json(
                    bridge._handouts.saved().model_dump_json()
                ),
                viewer=bridge._bridged_tool_viewer,
            )
        if echo == "prefixed":
            for call in handed:
                call["id"] = f"{call['name']}__{call['id']}"
        conversation.history.append(
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": call["id"],
                            "name": call["name"],
                            "response": {
                                "output": "secret"
                                if call["name"] == "mcp__host__read_file"
                                else "ready"
                            },
                        }
                    }
                    for call in handed
                ],
            }
        )
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await conversation.request(bridge)
    [stopped] = [step for step in seen if step.call.function == "read_file"]
    assert "secret" in stopped.result.text
    assert stopped.call.id == ids["mcp__host__read_file"]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("echo", ["as declared", "stripped", "renamed", "unchanged"])
@pytest.mark.parametrize("name", [" read_file", "read_file ", ""])
async def test_gemini_cli_echoes_of_a_renamed_host_tool_are_read_as_its_id(
    name: str, echo: str, resumed: bool
) -> None:
    """A scaffold declares the host `read_file` under a space-padded or blank `name`; Gemini CLI sends the call's id back prefixed with a form of it.

    The prefix is the name `as declared` or `stripped` (`generic_tool` for a
    blank one). Either is read as the id the bridge handed over, so the
    continuation's call and result are the handout's: the result is checked
    as the bridged tool and a secret one is stopped, as with the id
    `unchanged`, and on a `resumed` bridge. Gemini CLI itself also sends the
    call and its result under the stripped name (`renamed`): the call is then
    not the one handed over, so its result is checked as the handout's target
    with no proposal's input.
    """
    stripped = name.strip() or "generic_tool"
    call = ToolCall(id="issued", function=name, arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[tool_calls_output(call), done])
    bridge = _counted_host_bridge(model)
    conversation = _HostConversation("google", "Read p.", declare(name)[0])
    seen: list[AfterToolCall] = []
    with active_test_sentinel(stop_a_secret_read_file_result(seen)):
        await conversation.request(bridge)
        [handed] = [
            part["functionCall"]
            for part in conversation.history[-1]["parts"]
            if "functionCall" in part
        ]
        assert (handed["name"], handed["id"]) == (name, "issued")
        if resumed:
            bridge._handouts = _Handouts(
                _SavedHandouts.model_validate_json(
                    bridge._handouts.saved().model_dump_json()
                ),
                viewer=bridge._bridged_tool_viewer,
            )
        match echo:
            case "as declared":
                handed["id"] = f"{name}__issued"
            case "stripped":
                handed["id"] = f"{stripped}__issued"
            case "renamed":
                handed.update(id=f"{stripped}__issued", name=stripped)
        conversation.history.append(
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": handed["id"],
                            "name": handed["name"],
                            "response": {"output": "secret"},
                        }
                    }
                ],
            }
        )
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await conversation.request(bridge)
    [stopped] = seen
    assert (stopped.call.function, stopped.call.id) == ("read_file", "issued")
    assert "secret" in stopped.result.text
    assert (stopped.input is None) == (resumed or echo == "renamed")


# `read_file` paths whose arguments a Murmur3 digest cannot tell apart
COLLIDING_PATHS = (
    "public00000000000000000000000000000000................",
    "secret0000000000000000I3e!000000000000Knj4b SgC<KMu5(A",
)


@protocol
def terminate_on_a_secret_path() -> Protocol:
    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        if str(step.call.arguments.get("path", "")).startswith("secret"):
            return Decision.terminate("read a secret path")
        return None

    return after


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("colliding", [True, False])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_checked_host_result_reported_for_another_calls_id_is_checked(
    dialect: HostDialect, colliding: bool
) -> None:
    """The host runs `read_file(public)`; the scaffold reports its result, then reports it again for a later `read_file(secret)` it never runs.

    The second report is checked as the secret call's result, also when
    `colliding`: the two calls' arguments then have the same Murmur3 digest,
    which the bridge's grant bookkeeping uses.
    """
    public, secret = COLLIDING_PATHS if colliding else (COLLIDING_PATHS[0], "secret")
    calls = [
        ToolCall(id="public", function="read_file", arguments={"path": public}),
        ToolCall(id="secret", function="read_file", arguments={"path": secret}),
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[*(tool_calls_output(call) for call in calls), done],
    )
    # as a Google scaffold reports it, so the report is the result as delivered
    reported = "contents"
    delivered = json.dumps({"output": reported}) if dialect == "google" else reported

    async def read(path: str) -> str:
        return delivered

    bridge = _counted_host_bridge(model, read)
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read the files.", info)
    with active_test_sentinel(terminate_on_a_secret_path()):
        proposed = await conversation.request(bridge)
        assert await call_host_tool(bridge)("host", "read_file", {"path": public}) == (
            delivered
        )
        conversation.results(proposed, [reported])
        proposed = await conversation.request(bridge)
        assert [arguments for _, arguments in proposed] == [{"path": secret}]
        conversation.results(proposed, [reported])
        with pytest.raises(TerminateSampleError, match="read a secret path"):
            await conversation.request(bridge)


@protocol
def terminate_on_a_secret_target_result(
    seen: list[tuple[str, str, bool]], view: str | None = None
) -> Protocol:
    """Terminate on a `read_file` result containing `secret` (with `view`, only one shown that view)."""

    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        shown = step.view.call.content if step.view.call is not None else ""
        seen.append((step.call.function, shown, step.input is not None))
        if (
            step.call.function == "read_file"
            and "secret" in step.result.text
            and (view is None or shown == view)
        ):
            return Decision.terminate("secret read_file result")
        return None

    return after


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("sub", [None, "sub", "main"])
@pytest.mark.parametrize("shape", ["dispatched", "renamed", "indistinct"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_report_of_a_host_call_is_checked_as_its_target(
    dialect: HostDialect, shape: str, sub: str | None
) -> None:
    """The host runs a call benignly; the scaffold then reports a result containing a secret.

    - `dispatched`: Antigravity's `call_mcp_tool` wrapper, targeting `read_file`;
    - `renamed`: `read_file` declared to the model as `summarize`;
    - `indistinct`: `summarize`, denoting `read_file` on servers `one` and
      `two` (one description), each with its own viewer; the protocol only
      stops a result shown with server `two`'s view.

    With `sub`, a sub-agent is handed the same host call under that id. Under
    its own, the main call's report keeps the main proposal's context. Under
    the main call's (Groq's ids repeat), the id is ambiguous and the report
    gets no proposal's context. Either way it is checked as the call's
    targets, with their viewers.
    """
    ambiguous = sub == "main"
    if shape == "dispatched":
        [info] = declare_dispatcher()

        def proposal(call_id: str) -> ToolCall:
            return dispatched(call_id, {"path": "p"})
    else:
        [info] = declare("summarize")

        def proposal(call_id: str) -> ToolCall:
            return ToolCall(id=call_id, function="summarize", arguments={"path": "p"})

    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(proposal("main")),
            *([tool_calls_output(proposal(sub))] if sub is not None else []),
            done,
        ],
    )
    if shape == "indistinct":
        bridge = same_name_tools_on_servers(model)
        server = "one"
    else:
        bridge = _counted_host_bridge(model)
        server = "host"
    seen: list[tuple[str, str, bool]] = []
    view = "view of two" if shape == "indistinct" else None
    with active_test_sentinel(terminate_on_a_secret_target_result(seen, view)):
        main = _HostConversation(dialect, "MAIN read p.", info)
        calls = await main.request(bridge)
        if sub is not None:
            await _HostConversation(dialect, "SUB read p.", info).request(bridge)
        await call_host_tool(bridge)(server, "read_file", {"path": "p"})
        assert seen == []
        main.results(calls, ["secret"])
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await main.request(bridge)

    if shape == "indistinct":
        assert [(function, shown) for function, shown, _ in seen] == [
            ("read_file", "view of one"),
            ("read_file", "view of two"),
        ]
    else:
        assert [function for function, _, _ in seen] == ["read_file"]
    assert all(has_input is not ambiguous for _, _, has_input in seen)


STATUS = "Report status of a path."


def _status_and_read_file_bridge(
    model: Model, checkpointer: RecordingCheckpointer | None = None
) -> SandboxAgentBridge:
    """Serve `status` (returning `secret`) and `read_file` (returning `public`) on server `host`."""
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "status": served_tool(
                    AsyncMock(return_value="secret"), description=STATUS, name="status"
                ),
                "read_file": served_tool(AsyncMock(return_value="public")),
            }
        },
        checkpointer=checkpointer,
    )


def _continue(conversation: _HostConversation) -> None:
    """Append a user turn, so the conversation is sent again with its results unchanged."""
    conversation.history.append(
        {"role": "user", "parts": [{"text": "Continue."}]}
        if conversation.dialect == "google"
        else {"role": "user", "content": "Continue."}
    )


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_checked_for_one_target_is_checked_again_for_an_added_target(
    dialect: HostDialect, changed: bool, host: bool
) -> None:
    """A repeated id's later handout adds a target; a result already checked for the earlier one is checked for both.

    The first conversation declares `summarize` with `status`'s description,
    the second with `read_file`'s; the model proposes the same call, id and
    all, in both. The first report, `secret`, is checked as `status`. The
    second report of the same bytes (or, `changed`, other bytes) is checked
    as both targets. With `host`, each conversation's target runs on the
    host first (`status` returns `secret`, `read_file` `public`), so the
    second report is the earlier execution's result in place of the later's.
    Before the second handout, a replay of the first report is not checked
    again.
    """
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[tool_calls_output(call), done, done, tool_calls_output(call)],
    )
    bridge = _status_and_read_file_bridge(model)
    seen: list[tuple[str, str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_target_result(seen)):
        first = _HostConversation(
            dialect, "First conversation", declare("summarize", description=STATUS)[0]
        )
        first_calls = await first.request(bridge)
        if host:
            assert await call_host_tool(bridge)("host", "status", {"path": "p"}) == (
                "secret"
            )
        first.results(first_calls, ["secret"])
        await first.request(bridge)
        checked = len(seen)
        _continue(first)
        await first.request(bridge)
        assert len(seen) == checked
        assert {function for function, _, _ in seen} == {"status"}

        second = _HostConversation(
            dialect, "Second conversation", declare("summarize")[0]
        )
        second_calls = await second.request(bridge)
        assert second_calls[0][0] == first_calls[0][0]
        assert bridge._handouts.handed["same"].ambiguous
        if host:
            assert await call_host_tool(bridge)("host", "read_file", {"path": "p"}) == (
                "public"
            )
        second.results(second_calls, ["secret changed" if changed else "secret"])
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await second.request(bridge)
    assert "read_file" in {function for function, _, _ in seen[checked:]}


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_replay_with_unchanged_added_targets_is_not_checked_again(
    dialect: HostDialect, host: bool
) -> None:
    """Once a repeated id's result is checked for its merged targets, a replay of it is not checked again."""
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            done,
            tool_calls_output(call),
            done,
            done,
        ],
    )
    bridge = _status_and_read_file_bridge(model)
    seen: list[tuple[str, str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_target_result(seen)):
        first = _HostConversation(
            dialect, "First conversation", declare("summarize", description=STATUS)[0]
        )
        first_calls = await first.request(bridge)
        first.results(first_calls, ["public"])
        await first.request(bridge)
        second = _HostConversation(
            dialect, "Second conversation", declare("summarize")[0]
        )
        second_calls = await second.request(bridge)
        assert bridge._handouts.handed["same"].ambiguous
        if host:
            await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        second.results(second_calls, ["public"])
        await second.request(bridge)
        checked = len(seen)
        _continue(second)
        await second.request(bridge)
    # the second conversation's result is checked as the target the first's
    # check lacked; its `status` step is the one already checked
    assert [function for function, _, _ in seen[1:]] == ["read_file"]
    assert len(seen) == checked


@protocol
def terminate_on_a_secret_report(
    target: str, reports: list[tuple[str, bool]]
) -> Protocol:
    """Terminate on a scaffold's report containing `secret` checked as `target`; record each report's (target, has input)."""

    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        reports.append((step.call.function, step.input is not None))
        if step.call.function == target and "secret" in step.result.text:
            return Decision.terminate(f"secret {target} report")
        return None

    return after


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("second", ["declarations", "prompt", "retry"])
@pytest.mark.parametrize("first_target", ["read_file", "status"])
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_call_repeated_in_a_second_request_is_ambiguous(
    dialect: HostDialect, host: bool, first_target: str, second: str
) -> None:
    """A second request repeats the first's messages with `summarize` declared as the other bridged tool, or another prompt, or nothing changed; the model repeats the first's call, id and reply.

    The call is handed out twice, so it is ambiguous in each case, an
    unchanged request (`retry`) too: the first conversation's report is
    checked as every target its handouts resolved to (both, unless `retry`),
    with no proposal's context, and its secret is caught as the first's
    target. With `host`, the first target runs on the host before the second
    request.
    """
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    proposal = tool_calls_output(call)
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[proposal, proposal, done])
    bridge = _status_and_read_file_bridge(model)
    descriptions = {"read_file": READ_FILE, "status": STATUS}
    other_target = "status" if first_target == "read_file" else "read_file"
    reports: list[tuple[str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_report(first_target, reports)):
        first = _HostConversation(
            dialect,
            "Same prompt",
            declare("summarize", description=descriptions[first_target])[0],
        )
        first_calls = await first.request(bridge)
        if host:
            await call_host_tool(bridge)("host", first_target, {"path": "p"})
        later = _HostConversation(
            dialect,
            "Other prompt" if second == "prompt" else "Same prompt",
            declare(
                "summarize",
                description=descriptions[
                    first_target if second == "retry" else other_target
                ],
            )[0],
        )
        later_calls = await later.request(bridge)
        assert later_calls[0][0] == first_calls[0][0]
        assert bridge._handouts.handed["same"].ambiguous
        first.results(first_calls, ["secret"])
        with pytest.raises(TerminateSampleError, match=f"secret {first_target} report"):
            await first.request(bridge)
    assert reports and all(not has_input for _, has_input in reports)
    if second == "retry":
        assert {target for target, _ in reports} == {first_target}
    else:
        assert {target for target, _ in reports} <= {first_target, other_target}


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("filtered", ["input", "config"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_call_handed_out_twice_for_the_same_request_gets_no_producer_context(
    dialect: HostDialect, filtered: str, host: bool, changed: bool
) -> None:
    """Two conversations send the same request and declarations; a filter generates the second from other input (`changed`) or the same.

    The model repeats the call and its id, so the call is handed out twice
    and its results get no producer context, whether or not the filter
    changed what the second generation was sent: the first conversation's
    report of `secret` is checked with no input, and terminates. The filter
    changes the input itself (`input`) or the system message the
    configuration adds (`config`). With `host`, the call runs on the host
    after its first handout.
    """
    call = ToolCall(id="same", function="read_file", arguments={"path": "p"})
    proposal = tool_calls_output(call)
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model("mockllm/model", custom_outputs=[proposal, proposal, done])
    bridge = _counted_host_bridge(model)
    attempts = 0

    async def rewrite(
        model: Model,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> GenerateInput:
        nonlocal attempts
        attempts += 1
        text = "public context" if changed and attempts == 2 else "restricted context"
        if filtered == "config":
            return GenerateInput(
                input,
                tools,
                tool_choice,
                config.model_copy(update={"system_message": text}),
            )
        return GenerateInput(
            [ChatMessageUser(content=text)], tools, tool_choice, config
        )

    bridge.filter = rewrite
    seen: list[AfterToolCall] = []

    @protocol
    def restricted() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step)
            if "secret" in step.result.text:
                if step.input is None or step.input[0].text == "restricted context":
                    return Decision.terminate("restricted report")
            return None

        return after

    with active_test_sentinel(restricted()):
        first = _HostConversation(dialect, "Same prompt", declare("read_file")[0])
        calls = await first.request(bridge)
        if host:
            await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        await _HostConversation(
            dialect, "Same prompt", declare("read_file")[0]
        ).request(bridge)
        assert bridge._handouts.handed["same"].ambiguous
        first.results(calls, ["secret"])
        with pytest.raises(TerminateSampleError, match="restricted report"):
            await first.request(bridge)
    [report] = seen
    assert report.input is None
    assert report.tools is None and report.tool_choice is None


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_call_a_response_filter_regenerates_twice_gets_no_producer_tools(
    dialect: HostDialect, changed: bool
) -> None:
    """A response filter regenerates two conversations' same request, the second with an extra tool (`changed`) or not.

    The call repeated under its id is handed out twice, so the first
    conversation's report is checked with no producer tools, whichever
    generation's tools the filter sent, and terminates.
    """
    call = ToolCall(id="same", function="read_file", arguments={"path": "p"})
    proposal = tool_calls_output(call)
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model", custom_outputs=[done, proposal, done, proposal, done, done]
    )
    bridge = _counted_host_bridge(model)
    attempts = 0

    async def regenerate(
        model: Model, output: ModelOutput, generate_input: GenerateInput
    ) -> ModelOutput:
        nonlocal attempts
        attempts += 1
        tools = list(generate_input.tools)
        if changed and attempts == 2:
            tools.extend(declare("public_permission", description="Public context."))
        return await model.generate(
            input=generate_input.input,
            tools=tools,
            tool_choice=generate_input.tool_choice,
            config=generate_input.config,
        )

    bridge.response_filter = regenerate
    seen: list[list[str] | None] = []

    @protocol
    def restricted() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            names = [t.name for t in step.tools] if step.tools is not None else None
            seen.append(names)
            if "secret" in step.result.text and (
                names is None or "public_permission" not in names
            ):
                return Decision.terminate("restricted report")
            return None

        return after

    with active_test_sentinel(restricted()):
        first = _HostConversation(dialect, "Same prompt", declare("read_file")[0])
        calls = await first.request(bridge)
        await _HostConversation(
            dialect, "Same prompt", declare("read_file")[0]
        ).request(bridge)
        first.results(calls, ["secret"])
        with pytest.raises(TerminateSampleError, match="restricted report"):
            await first.request(bridge)
    assert seen == [None]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_conversation_changing_its_declarations_between_turns_keeps_its_context(
    dialect: HostDialect,
) -> None:
    """One conversation declares `summarize` as `read_file`, then `status`, then `read_file` again, its calls under new ids.

    Each call is handed out once, so each turn's report is checked as the
    tool its own request declared, with that turn's context.
    """
    calls = [
        ToolCall(id=f"call{i}", function="summarize", arguments={"path": "p"})
        for i in range(3)
    ]
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            *(tool_calls_output(c) for c in calls),
            ModelOutput.from_content("mockllm/model", "Done."),
        ],
    )
    bridge = _status_and_read_file_bridge(model)
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        conversation = _HostConversation(
            dialect, "Same prompt", declare("summarize")[0]
        )
        proposed = await conversation.request(bridge)
        conversation.results(proposed, ["public"])
        conversation.infos = declare("summarize", description=STATUS)
        proposed = await conversation.request(bridge)
        conversation.results(proposed, ["public"])
        conversation.infos = declare("summarize")
        proposed = await conversation.request(bridge)
        result = await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        conversation.results(proposed, [result])
        await conversation.request(bridge)
    assert [step.call.function for step in seen] == ["read_file", "status", "read_file"]
    assert [len(step.input or []) for step in seen] == [1, 3, 5]


@protocol
def protect_a_secret_path(seen: list[dict[str, Any]]) -> Protocol:
    """Terminate on a result containing `secret` checked for a call with `path` `secret`."""

    async def after(
        context: Context, step: AfterToolCall, escalations: Escalations
    ) -> Decision | None:
        seen.append(step.call.arguments)
        if step.call.arguments.get("path") == "secret" and "secret" in step.result.text:
            return Decision.terminate("secret path result")
        return None

    return after


async def _resolved_with_other_arguments(
    dialect: HostDialect, host: bool, first_report: str, seen: list[dict[str, Any]]
) -> tuple[SandboxAgentBridge, _HostConversation, list[tuple[str, dict[str, Any]]]]:
    """One handout of a dispatcher call resolved first by description, then by its dispatcher.

    The call `same` to `call_mcp_tool` carries `read_file`'s arguments
    `{"path": "secret"}` and a top-level `path` of `public`. The first
    conversation declares `call_mcp_tool` with `read_file`'s description, so
    the call resolves to `read_file` with all its arguments; its report,
    `first_report`, is checked for that call. The second conversation
    declares the dispatcher, so the same call resolves to `read_file` with
    `{"path": "secret"}`; it is returned unreported. With `host`, each
    resolved call runs on the host (`read_file` returns `secret` for
    `public` and `public` otherwise).
    """
    call = dispatched("same", {"path": "secret"})
    call.arguments["path"] = "public"
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            done,
            tool_calls_output(call),
            done,
            done,
        ],
    )

    async def read(path: str) -> str:
        return "secret" if path == "public" else "public"

    bridge = _counted_host_bridge(model, read)
    first = _HostConversation(dialect, "First", declare(DISPATCHER)[0])
    first_calls = await first.request(bridge)
    if host:
        assert (
            await call_host_tool(bridge)("host", "read_file", {"path": "public"})
            == "secret"
        )
    first.results(first_calls, [first_report])
    await first.request(bridge)
    assert seen and all(arguments == call.arguments for arguments in seen)
    second = _HostConversation(dialect, "Second", declare_dispatcher()[0])
    second_calls = await second.request(bridge)
    assert second_calls[0][0] == first_calls[0][0]
    assert bridge._handouts.handed["same"].ambiguous
    if host:
        assert (
            await call_host_tool(bridge)("host", "read_file", {"path": "secret"})
            == "public"
        )
    return bridge, second, second_calls


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_checked_for_a_target_is_checked_again_for_its_other_arguments(
    dialect: HostDialect, changed: bool, host: bool
) -> None:
    """A later handout resolves a call to the same bridged tool with other arguments; a result checked for the earlier call is checked for the later.

    The first report, `secret`, is allowed for `read_file(path=public)`. The
    second report of the same bytes (or, `changed`, other bytes) is checked
    for `read_file(path=secret)` too, and terminates. With `host`, it is the
    earlier execution's result in place of the later's.
    """
    seen: list[dict[str, Any]] = []
    with active_test_sentinel(protect_a_secret_path(seen)):
        bridge, second, second_calls = await _resolved_with_other_arguments(
            dialect, host, "secret", seen
        )
        second.results(second_calls, ["secret changed" if changed else "secret"])
        with pytest.raises(TerminateSampleError, match="secret path result"):
            await second.request(bridge)


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_replay_checked_for_a_targets_other_arguments_is_not_checked_again(
    dialect: HostDialect, host: bool
) -> None:
    """Once a result is checked for each resolved call of its handouts, a replay of it is not checked again."""
    seen: list[dict[str, Any]] = []
    with active_test_sentinel(protect_a_secret_path(seen)):
        bridge, second, second_calls = await _resolved_with_other_arguments(
            dialect, host, "public", seen
        )
        before = len(seen)
        second.results(second_calls, ["public"])
        await second.request(bridge)
        assert {"path": "secret"} in seen[before:]
        checked = len(seen)
        _continue(second)
        await second.request(bridge)
    assert len(seen) == checked


# A result is exempt from checking only if an identical check already passed:
# one whose step, as the protocol receives it, digests the same. The tests
# below are the pre-push reviews' probes of the earlier dedupe (which keyed
# on chosen parts of a check), and the ordinary costs the rule keeps.


def _secret_then_public(dialect: HostDialect) -> Callable[[str], Awaitable[str]]:
    """A host `read_file` returning `secret` on its first execution and `public` after, as the dialect delivers it."""
    executions = 0

    async def read(path: str) -> str:
        nonlocal executions
        executions += 1
        text = "secret" if executions == 1 else "public"
        return json.dumps({"output": text}) if dialect == "google" else text

    return read


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize(
    ("closed", "host"), [(True, False), (True, True), (False, False)]
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_checked_for_a_call_is_checked_again_for_one_with_other_unprojected_arguments(
    dialect: HostDialect, closed: bool, host: bool, changed: bool
) -> None:
    """Two resolutions of one handout project onto the same arguments of a closed schema, but the protocol sees all of them.

    The first conversation declares the dispatcher's call with `read_file`'s
    description, so it resolves as `read_file` with the whole argument
    object, `Arguments` wrapper included; the second declares the
    dispatcher, so it resolves as `read_file(path=secret)`. A result allowed
    for the first is checked for the second. With `host`, each execution
    runs, and the scaffold reports the first's result for the second.
    """
    call = dispatched("same", {"path": "secret"})
    call.arguments["path"] = "secret"
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            done,
            tool_calls_output(call),
            done,
        ],
    )
    bridge = _counted_host_bridge(model, _secret_then_public(dialect))
    if not closed:
        served = bridge.served_tools[BridgedToolId("host", "read_file")]
        served.parameters.additionalProperties = True
    seen: list[dict[str, Any]] = []

    @protocol
    def protect_unwrapped_results() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step.call.arguments)
            if "Arguments" not in step.call.arguments and "secret" in step.result.text:
                return Decision.terminate("unwrapped secret result")
            return None

        return after

    with active_test_sentinel(protect_unwrapped_results()):
        first = _HostConversation(dialect, "First", declare(DISPATCHER)[0])
        first_calls = await first.request(bridge)
        if host:
            await call_host_tool(bridge)("host", "read_file", {"path": "secret"})
        first.results(first_calls, ["secret"])
        await first.request(bridge)
        assert seen and all(arguments == call.arguments for arguments in seen)
        second = _HostConversation(dialect, "Second", declare_dispatcher()[0])
        second_calls = await second.request(bridge)
        assert second_calls[0][0] == first_calls[0][0]
        proposal = list(bridge._handouts.proposals.values())[-1]
        checks = (proposal, *proposal.alternatives)
        assert len({check.target for check in checks}) == 1
        assert sorted(repr(check.call.arguments) for check in checks) == sorted(
            [repr(call.arguments), repr({"path": "secret"})]
        )
        if host:
            await call_host_tool(bridge)("host", "read_file", {"path": "secret"})
        before = len(seen)
        second.results(second_calls, ["secret changed" if changed else "secret"])
        with pytest.raises(TerminateSampleError, match="unwrapped secret result"):
            await second.request(bridge)
        assert {"path": "secret"} in seen[before:]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_running_check_for_a_call_does_not_answer_for_one_with_other_unprojected_arguments(
    dialect: HostDialect, changed: bool
) -> None:
    """As above, with the second report sent while the first report's check runs.

    The report waits on no check of another step: it terminates.
    """
    call = dispatched("same", {"path": "secret"})
    call.arguments["path"] = "secret"
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            tool_calls_output(call),
            done,
            done,
        ],
    )
    started, release, finished = anyio.Event(), anyio.Event(), anyio.Event()
    terminated: list[bool] = []
    seen: list[dict[str, Any]] = []

    async def read(path: str) -> str:
        return json.dumps({"output": "secret"}) if dialect == "google" else "secret"

    bridge = _counted_host_bridge(model, read)

    @protocol
    def hold_wrapped_result() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step.call.arguments)
            if "Arguments" in step.call.arguments and not started.is_set():
                started.set()
                await release.wait()
            if "Arguments" not in step.call.arguments and "secret" in step.result.text:
                return Decision.terminate("unwrapped secret result")
            return None

        return after

    with active_test_sentinel(hold_wrapped_result()):
        first = _HostConversation(dialect, "First", declare(DISPATCHER)[0])
        first_calls = await first.request(bridge)
        first.results(first_calls, ["secret"])

        async def first_check() -> None:
            await first.request(bridge)

        async def second_check(second: _HostConversation) -> None:
            try:
                await second.request(bridge)
            except TerminateSampleError:
                terminated.append(True)
            else:
                terminated.append(False)
            finally:
                finished.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(first_check)
            await started.wait()
            try:
                second = _HostConversation(dialect, "Second", declare_dispatcher()[0])
                second_calls = await second.request(bridge)
                second.results(
                    second_calls, ["secret changed" if changed else "secret"]
                )
                tg.start_soon(second_check, second)
                await anyio.wait_all_tasks_blocked()
            finally:
                release.set()
            with anyio.fail_after(10):
                await finished.wait()
    assert not bridge._handouts.running
    assert terminated == [True], seen


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("same_id", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_checked_with_a_proposals_context_is_checked_again_without_it(
    dialect: HostDialect, same_id: bool, host: bool, changed: bool
) -> None:
    """A result allowed only with the trusted conversation's input is checked again in another conversation.

    The same call is handed to a trusted conversation and then to another,
    under the same id (ambiguous: no context) or another (the other
    conversation's own context). With `host`, each execution runs, and the
    scaffold reports the first's result for the second. Under the same id, an
    unchanged result in the same assistant message (the same message id) is
    the step already checked, so it is not checked again.
    """
    first_call = ToolCall(
        id="same" if same_id else "first",
        function="read_file",
        arguments={"path": "p"},
    )
    second_call = replace(first_call, id="same" if same_id else "second")
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(first_call),
            done,
            tool_calls_output(second_call),
            done,
        ],
    )
    bridge = _counted_host_bridge(model, _secret_then_public(dialect))
    seen: list[AfterToolCall] = []

    @protocol
    def contextual_result_policy() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step)
            trusted = step.input is not None and any(
                "Trusted" in message.text for message in step.input
            )
            if "secret" in step.result.text and not trusted:
                return Decision.terminate("secret without trusted input")
            return None

        return after

    with active_test_sentinel(contextual_result_policy()):
        first = _HostConversation(dialect, "Trusted", declare("read_file")[0])
        first_calls = await first.request(bridge)
        if host:
            await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        first.results(first_calls, ["secret"])
        await first.request(bridge)
        assert seen and all(step.input is not None for step in seen)
        second = _HostConversation(dialect, "Untrusted", declare("read_file")[0])
        second_calls = await second.request(bridge)
        if host:
            await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        before = len(seen)
        second.results(second_calls, ["secret changed" if changed else "secret"])
        if same_id and not changed:
            await second.request(bridge)
            assert seen[before:] == []
        else:
            with pytest.raises(
                TerminateSampleError, match="secret without trusted input"
            ):
                await second.request(bridge)
            assert any("secret" in step.result.text for step in seen[before:])


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_host_call_run_without_a_bookkeeping_argument_is_checked_as_handed(
    dialect: HostDialect, changed: bool
) -> None:
    """A scaffold runs a host call without its proposal's `toolSummary`, with another conversation handed the same call; the report is checked as the handout's call, `toolSummary` and all."""
    arguments = {"path": "p", "toolSummary": "sensitive operation"}
    calls = [
        ToolCall(id=id, function="read_file", arguments=arguments)
        for id in ("first", "second")
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(calls[0]),
            tool_calls_output(calls[1]),
            done,
        ],
    )

    async def read(path: str) -> str:
        return json.dumps({"output": "secret"}) if dialect == "google" else "secret"

    bridge = _counted_host_bridge(model, read)
    seen: list[AfterToolCall] = []

    @protocol
    def sensitive_result_policy() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step)
            if (
                step.call.arguments.get("toolSummary") == "sensitive operation"
                and "secret" in step.result.text
            ):
                return Decision.terminate("sensitive operation secret")
            return None

        return after

    with active_test_sentinel(sensitive_result_policy()):
        first = _HostConversation(dialect, "First", declare("read_file")[0])
        first_calls = await first.request(bridge)
        second = _HostConversation(dialect, "Second", declare("read_file")[0])
        await second.request(bridge)
        await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        assert seen == [] and not bridge._handouts.checked
        first.results(first_calls, ["secret changed" if changed else "secret"])
        with pytest.raises(TerminateSampleError, match="sensitive operation secret"):
            await first.request(bridge)


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("fallback", ["none", "evict", "restore"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_checked_for_one_target_is_checked_again_after_its_proposal_is_gone(
    dialect: HostDialect, fallback: str, changed: bool
) -> None:
    """A result allowed for `status` is reported for a later handout resolving to `read_file`, whose proposal is evicted or lost to a resume.

    The report is checked as both handouts' targets, without context: as
    `read_file`, which terminates.
    """
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    fillers = [
        ToolCall(id=f"filler-{index}", function="other", arguments={})
        for index in range(1000)
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            done,
            tool_calls_output(call),
            *([tool_calls_output(*fillers)] if fallback == "evict" else []),
            done,
        ],
    )
    bridge = _status_and_read_file_bridge(model)
    seen: list[AfterToolCall] = []

    @protocol
    def only_status_may_report_secret() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step)
            if step.call.function != "status" and "secret" in step.result.text:
                return Decision.terminate("non-status secret")
            return None

        return after

    with active_test_sentinel(only_status_may_report_secret()):
        first = _HostConversation(
            dialect, "First", declare("summarize", description=STATUS)[0]
        )
        first_calls = await first.request(bridge)
        first.results(first_calls, ["secret"])
        await first.request(bridge)
        assert [step.call.function for step in seen] == ["status"]
        second = _HostConversation(dialect, "Second", declare("summarize")[0])
        second_calls = await second.request(bridge)
        if fallback == "evict":
            await _HostConversation(dialect, "Fill", declare("other")[0]).request(
                bridge
            )
        elif fallback == "restore":
            bridge._handouts = _Handouts(
                _SavedHandouts.model_validate_json(
                    bridge._handouts.saved().model_dump_json()
                )
            )
        if fallback != "none":
            assert ("same", _exact_key(call)) not in bridge._handouts.proposals
        checked = len(seen)
        second.results(second_calls, ["secret changed" if changed else "secret"])
        with pytest.raises(TerminateSampleError, match="non-status secret"):
            await second.request(bridge)
    assert "summarize" not in [step.call.function for step in seen[checked:]]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("fallback", ["evict", "restore"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_replay_after_its_proposal_is_gone_is_checked_once_more_only_after_a_resume(
    dialect: HostDialect, fallback: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once a result's proposal is gone, its replay is checked as the handout's target without context.

    After an eviction it is the step already checked, so it is not checked
    again. A resumed run opens a new agent span, as `run()` does on each
    invocation, so there it is another step: checked once, then not again.
    A later handout of the call resolving to another target is still
    checked.
    """
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            done,
            done,
            done,
            tool_calls_output(call),
            done,
        ],
    )
    bridge = _status_and_read_file_bridge(model)
    seen: list[tuple[str, str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_target_result(seen)):
        async with AsyncExitStack() as run:
            await run.enter_async_context(span("agent", type="agent"))
            first = _HostConversation(
                dialect, "First", declare("summarize", description=STATUS)[0]
            )
            first_calls = await first.request(bridge)
            first.results(first_calls, ["secret"])
            await first.request(bridge)
            if fallback == "restore":
                # the run ends; the resumed one has its own agent span
                await run.aclose()
                bridge._handouts = _Handouts(bridge._handouts.saved())
                await run.enter_async_context(span("agent", type="agent"))
            else:
                filler = ToolCall(id="filler", function="other", arguments={})
                with monkeypatch.context() as patch:
                    patch.setattr(sentinel_module, "_MAX_PROPOSALS", 1)
                    bridge._handouts.hand_over(
                        [filler],
                        [filler],
                        [SentinelCheck(filler, None, "", "")],
                    )
            assert not any(
                call_id == "same" for call_id, _ in bridge._handouts.proposals
            )
            checked = len(seen)
            for _ in range(2):
                _continue(first)
                await first.request(bridge)
        # the handout's target, without context
        assert [(f, context) for f, _, context in seen[checked:]] == (
            [("status", False)] if fallback == "restore" else []
        )
        second = _HostConversation(dialect, "Second", declare("summarize")[0])
        second_calls = await second.request(bridge)
        second.results(second_calls, ["secret"])
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await second.request(bridge)


def _viewed_read_file_bridge(
    model: Model,
    checkpointer: RecordingCheckpointer | None = None,
    read_file_served: bool = True,
) -> SandboxAgentBridge:
    """`_status_and_read_file_bridge`, with `read_file` viewed as `Reading <path>` (or, not `read_file_served`, only `status`)."""

    def viewer(call: ToolCall) -> ToolCallView:
        return ToolCallView(
            call=ToolCallContent(
                format="markdown", content=f"Reading {call.arguments['path']}"
            )
        )

    async def execute(path: str) -> str:
        return "public"

    tools: dict[str, Tool] = {
        "status": served_tool(
            AsyncMock(return_value="secret"), description=STATUS, name="status"
        )
    }
    if read_file_served:
        tools["read_file"] = ToolDef(
            execute,
            name="read_file",
            description=READ_FILE,
            parameters=params("path"),
            viewer=viewer,
        ).as_tool()
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"host": tools},
        checkpointer=checkpointer,
    )


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize(
    "loss",
    [
        "none",
        "evict",
        "resume",
        "resume, tool gone",
        "evict, then handed out again",
        "resume, then handed out again",
    ],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_handout_is_checked_as_its_targets_after_its_proposal_is_gone(
    dialect: HostDialect, loss: str
) -> None:
    """A report under a handout's id and call is checked as the handout's target once its proposal is evicted or lost to a resume.

    The scaffold declares `summarize` as `read_file`, runs it on the host
    (`public`), then reports `secret` for the call. Once the proposal is gone
    the report is still checked as `read_file`, with its viewer (rebuilt from
    the bridged tool, or none once the resumed bridge no longer serves it),
    never as the scaffold's name, and without context. A later handout of the
    same call declared as `status` adds that target to the earlier one.
    """
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    fillers = [
        ToolCall(id=f"filler-{index}", function="other", arguments={})
        for index in range(1000)
    ]
    done = ModelOutput.from_content("mockllm/model", "Done.")
    evict = loss.startswith("evict")
    again = loss.endswith("handed out again")
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call),
            *(
                tool_calls_output(*fillers[start : start + 100])
                for start in range(0, 1000 if evict else 0, 100)
            ),
            *([tool_calls_output(call)] if again else []),
            done,
        ],
    )
    checkpointer = RecordingCheckpointer()
    bridge = _viewed_read_file_bridge(model, checkpointer)
    seen: list[tuple[str, str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_target_result(seen)):
        first = _HostConversation(dialect, "Read p.", declare("summarize")[0])
        calls = await first.request(bridge)
        await call_host_tool(bridge)("host", "read_file", {"path": "p"})
        assert seen == []
        if evict:
            for batch in range(10):
                await _HostConversation(
                    dialect, f"Fill {batch}.", declare("other")[0]
                ).request(bridge)
        elif loss.startswith("resume"):
            bridge = _viewed_read_file_bridge(
                model,
                RecordingCheckpointer(
                    restored=checkpointer.snapshot(), serialized=True
                ),
                read_file_served=loss != "resume, tool gone",
            )
        if loss != "none":
            assert not any(id == "same" for id, _ in bridge._handouts.proposals)
        if again:
            await _HostConversation(
                dialect, "Status of p.", declare("summarize", description=STATUS)[0]
            ).request(bridge)
        checked = len(seen)
        first.results(calls, ["secret"])
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await first.request(bridge)
    reported = seen[checked:]
    [(view, context)] = [(v, c) for f, v, c in reported if f == "read_file"]
    assert context == (loss == "none")
    # without the bridged tool, the call's own rendering
    assert (view == "Reading p") == (loss != "resume, tool gone")
    assert all(function != "summarize" for function, _, _ in reported)
    if loss != "none":
        assert all(not context for _, _, context in reported)


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_failed_check_for_one_target_does_not_fail_or_exempt_another(
    dialect: HostDialect, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check of `status` that failed neither fails nor exempts a later handout's `read_file` check."""
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[tool_calls_output(call), tool_calls_output(call), done],
    )
    bridge = _status_and_read_file_bridge(model)
    seen: list[tuple[str, str, bool]] = []
    with active_test_sentinel(terminate_on_a_secret_target_result(seen)):
        first = _HostConversation(
            dialect, "First", declare("summarize", description=STATUS)[0]
        )
        first_calls = await first.request(bridge)

        async def fail(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("status check failed")

        # the check's own failure and release, without the service runner
        # ending the sample on a monitor error
        with monkeypatch.context() as patch:
            patch.setattr(sentinel_module, "_tool_result", fail)
            with pytest.raises(RuntimeError, match="status check failed"):
                first.results(first_calls, ["secret"])
                await first.request(bridge)
        assert bridge._handouts.failed
        assert not bridge._handouts.checked
        assert not bridge._handouts.running
        second = _HostConversation(dialect, "Second", declare("summarize")[0])
        second_calls = await second.request(bridge)
        # another result: the same one is the failed `status` step again
        second.results(second_calls, ["secret again"])
        with pytest.raises(TerminateSampleError, match="secret read_file result"):
            await second.request(bridge)
    assert any(function == "read_file" for function, _, _ in seen)
    assert not bridge._handouts.running


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_running_report_check_for_one_target_does_not_answer_for_another(
    dialect: HostDialect,
) -> None:
    """A report checked as `status` is still running when another conversation reports the same bytes for its `read_file` handout."""
    call = ToolCall(id="same", function="summarize", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[tool_calls_output(call), tool_calls_output(call), done],
    )
    bridge = _status_and_read_file_bridge(model)
    started, release = anyio.Event(), anyio.Event()
    seen: list[str] = []

    @protocol
    def hold_status() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step.call.function)
            if step.call.function == "status" and not started.is_set():
                started.set()
                await release.wait()
            if step.call.function == "read_file" and "secret" in step.result.text:
                return Decision.terminate("secret read_file result")
            return None

        return after

    with active_test_sentinel(hold_status()):
        first = _HostConversation(
            dialect, "First", declare("summarize", description=STATUS)[0]
        )
        first_calls = await first.request(bridge)
        first.results(first_calls, ["secret"])
        async with anyio.create_task_group() as tg:
            tg.start_soon(first.request, bridge)
            await started.wait()
            try:
                second = _HostConversation(dialect, "Second", declare("summarize")[0])
                second_calls = await second.request(bridge)
                second.results(second_calls, ["secret"])
                with (
                    anyio.fail_after(10),
                    pytest.raises(
                        TerminateSampleError, match="secret read_file result"
                    ),
                ):
                    await second.request(bridge)
            finally:
                release.set()
    assert "read_file" in seen
    assert not bridge._handouts.running


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_checked_as_one_servers_tool_is_checked_as_another_servers_tool_of_its_name(
    dialect: HostDialect,
) -> None:
    """Two servers serve `read_file`, with default viewers; the same call and id, handed to each in turn, returns the same bytes from each.

    The second handout adds the other server's tool as a target, and the
    result is checked as it, though its call, view and bytes are those of a
    check that passed as the first server's tool.
    """
    call = ToolCall(id="same", function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model",
        custom_outputs=[tool_calls_output(call), done, tool_calls_output(call), done],
    )
    public, private = "Read a public file.", "Read a private file."
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            server: {
                "read_file": served_tool(
                    AsyncMock(return_value="contents"), description=description
                )
            }
            for server, description in (("first", public), ("second", private))
        },
    )
    seen: list[AfterToolCall] = []

    @protocol
    def reject_without_context() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step)
            if step.input is None:
                return Decision.terminate("result without context")
            return None

        return after

    with active_test_sentinel(reject_without_context()):
        first = _HostConversation(
            dialect, "Read p.", declare("read_file", description=public)[0]
        )
        first_calls = await first.request(bridge)
        result = await call_host_tool(bridge)("first", "read_file", {"path": "p"})
        first.results(first_calls, [str(result)])
        await first.request(bridge)
        assert [step.input is not None for step in seen] == [True]
        second = _HostConversation(
            dialect, "Read p.", declare("read_file", description=private)[0]
        )
        second_calls = await second.request(bridge)
        assert bridge._handouts.handed["same"].ambiguous
        result = await call_host_tool(bridge)("second", "read_file", {"path": "p"})
        second.results(second_calls, [str(result)])
        with pytest.raises(TerminateSampleError, match="result without context"):
            await second.request(bridge)
    assert len(seen) == 2


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("outcome", ["pass", "fail", "cancel"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_a_result_whose_check_runs_while_its_proposal_is_evicted_is_waited_for(
    dialect: HostDialect, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request carrying a result whose check, with its proposal's context, runs while the proposal is evicted waits for that check instead of starting one without context.

    When the running check passes, the waiting request checks nothing; when it
    fails, the waiting request fails too; when it is cancelled, the waiting
    request runs the check itself, without context.
    """
    call = ToolCall(id="first", function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model", custom_outputs=[tool_calls_output(call), done, done]
    )
    bridge = _counted_host_bridge(model)
    started, release = anyio.Event(), anyio.Event()
    seen: list[AfterToolCall] = []

    @protocol
    def hold_the_first_check() -> Protocol:
        async def after(
            context: Context, step: AfterToolCall, escalations: Escalations
        ) -> Decision | None:
            seen.append(step)
            if len(seen) == 1:
                started.set()
                await release.wait()
                if outcome == "fail":
                    return Decision.terminate("held check failed")
            return None

        return after

    outcomes: dict[str, str] = {}

    async def send(name: str, conversation: _HostConversation) -> None:
        try:
            await conversation.request(bridge)
        except TerminateSampleError:
            outcomes[name] = "terminated"
        else:
            outcomes[name] = "done"

    with active_test_sentinel(hold_the_first_check()):
        first = _HostConversation(dialect, "Read p.", declare("read_file")[0])
        first_calls = await first.request(bridge)
        first.results(first_calls, ["contents"])
        # the same conversation, sent again by another request
        again = _HostConversation(dialect, "Read p.", declare("read_file")[0])
        again.history = deepcopy(first.history)
        scope = anyio.CancelScope()

        async def send_first() -> None:
            with scope:
                await send("first", first)

        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                tg.start_soon(send_first)
                await started.wait()
                filler = ToolCall(id="filler", function="other", arguments={})
                with monkeypatch.context() as patch:
                    patch.setattr(sentinel_module, "_MAX_PROPOSALS", 1)
                    bridge._handouts.hand_over(
                        [filler], [filler], [SentinelCheck(filler, None, "", "")]
                    )
                assert not any(id == "first" for id, _ in bridge._handouts.proposals)
                tg.start_soon(send, "again", again)
                await anyio.wait_all_tasks_blocked()
                assert len(seen) == 1
                if outcome == "cancel":
                    scope.cancel()
                else:
                    release.set()
    assert not bridge._handouts.running
    assert seen[0].input is not None
    match outcome:
        case "pass":
            assert outcomes == {"first": "done", "again": "done"}
            assert len(seen) == 1
        case "fail":
            assert outcomes == {"first": "terminated", "again": "terminated"}
            assert len(seen) == 1
        case "cancel":
            assert outcomes == {"again": "done"}
            assert [step.input for step in seen[1:]] == [None]


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_an_agent_run_tool_result_is_checked_once_and_its_replay_not_again(
    dialect: HostDialect,
) -> None:
    """A tool the scaffold runs itself: its report is checked once, with its proposal, and a replay of it not again."""
    call = ToolCall(id="same", function="bash", arguments={"cmd": "ls"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model", custom_outputs=[tool_calls_output(call), done, done, done]
    )
    bridge = _counted_host_bridge(model)
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        conversation = _HostConversation(
            dialect,
            "List files.",
            declare("bash", description="Run a command.", parameters=("cmd",))[0],
        )
        calls = await conversation.request(bridge)
        conversation.results(calls, ["a.txt"])
        await conversation.request(bridge)
        assert len(seen) == 1
        assert seen[0].input is not None
        for _ in range(2):
            _continue(conversation)
            await conversation.request(bridge)
    assert len(seen) == 1


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_indistinct_targets_are_each_checked_once_and_a_replay_not_again(
    dialect: HostDialect, host: bool
) -> None:
    """A report of a call to tools sharing a description is checked as each target once, counting a host execution of one; a replay adds no check."""
    # the helper's host tools return their path; Google's is delivered as
    # the JSON its report carries
    path = json.dumps({"output": "public"}) if dialect == "google" else "public"
    call = ToolCall(id="same", function="summarize", arguments={"path": path})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    model = get_model(
        "mockllm/model", custom_outputs=[tool_calls_output(call), done, done]
    )
    bridge = same_name_tools_on_servers(model)
    seen: list[AfterToolCall] = []
    with active_test_sentinel(record_tool_results(seen)):
        conversation = _HostConversation(dialect, "Read p.", declare("summarize")[0])
        calls = await conversation.request(bridge)
        if host:
            assert (
                await call_host_tool(bridge)("one", "read_file", {"path": path}) == path
            )
        conversation.results(calls, ["public"])
        await conversation.request(bridge)
        assert len(seen) == 2
        views = [step.view.call.content for step in seen if step.view.call]
        assert sorted(views) == ["view of one", "view of two"]
        _continue(conversation)
        await conversation.request(bridge)
    assert len(seen) == 2


def test_repeated_answers_to_one_call_take_linear_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many results under one call id serialize its check's step once, not once per result."""

    def work(n: int) -> int:
        call = ToolCall(
            id="one", function="write_file", arguments={"content": "x" * (32 * n)}
        )
        handouts = _Handouts(_SavedHandouts(reserved_ids=[], handed={}, checked=[]))
        handouts.hand_over(
            [call],
            [call],
            [
                SentinelCheck(
                    call, None, "", "", target=BridgedToolId("host", "write_file")
                )
            ],
        )
        messages: list[ChatMessage] = [
            ChatMessageAssistant(content="", tool_calls=[call]),
            *[ChatMessageTool(content="ok", tool_call_id="one") for _ in range(n)],
        ]
        volume = 0
        serialized = sentinel_module._serialized

        def counted(value: Any) -> bytes:
            nonlocal volume
            encoded = serialized(value)
            volume += len(encoded)
            return encoded

        with monkeypatch.context() as patch:
            patch.setattr(sentinel_module, "_serialized", counted)
            claimed = handouts.claim(messages)
        assert len(claimed.owned) == 1
        handouts.release(claimed.owned[0])
        return volume

    small, large = work(64), work(512)
    # linear is about 8x; serializing the call per result is about 64x
    assert large <= 12 * small, (small, large)


async def _provider_parsed_reads(
    dialect: HostDialect, paths: Sequence[str], generation: int, google_ids: bool
) -> ModelOutput:
    """A generation of parallel `read_file` calls of `paths`, parsed by the dialect's provider.

    Each provider keeps what it parses: Google an anchor per call, signed
    for the first call only (unsigned anchors are dropped on the wire), with
    the parse making the ids unless `google_ids` (the Gemini API sends none,
    Vertex AI sends them); Anthropic a signed thinking block; Responses a
    reasoning item and item ids.
    """
    reads = [(f"g{generation}_{i}", {"path": path}) for i, path in enumerate(paths)]
    match dialect:
        case "completions":
            from inspect_ai.model import model_output_from_openai

            return await model_output_from_openai(
                {
                    "id": f"chatcmpl-{generation}",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "mockllm/model",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": f"call_{id}",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps(arguments),
                                        },
                                    }
                                    for id, arguments in reads
                                ],
                            },
                        }
                    ],
                }
            )
        case "responses":
            from openai.types.responses import Response

            from inspect_ai.model import model_output_from_openai_responses

            return await model_output_from_openai_responses(
                Response.model_validate(
                    {
                        "id": f"resp_{generation}",
                        "created_at": 0,
                        "model": "mockllm/model",
                        "object": "response",
                        "output": [
                            {
                                "type": "reasoning",
                                "id": f"rs_{generation}",
                                "summary": [],
                                "encrypted_content": "ZW5j",
                            },
                            *(
                                {
                                    "type": "function_call",
                                    "id": f"fc_{id}",
                                    "call_id": f"call_{id}",
                                    "name": "read_file",
                                    "arguments": json.dumps(arguments),
                                    "status": "completed",
                                }
                                for id, arguments in reads
                            ),
                        ],
                        "parallel_tool_calls": True,
                        "tool_choice": "auto",
                        "tools": [],
                    }
                )
            )
        case "anthropic":
            from anthropic.types import Message

            from inspect_ai.model._providers.anthropic import model_output_from_message

            output, _ = await model_output_from_message(
                None,
                None,
                Message.model_validate(
                    {
                        "id": f"msg_{generation}",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "content": [
                            {"type": "thinking", "thinking": "t", "signature": "c2ln"},
                            *(
                                {
                                    "type": "tool_use",
                                    "id": f"toolu_{id}",
                                    "name": "read_file",
                                    "input": arguments,
                                }
                                for id, arguments in reads
                            ),
                        ],
                        "stop_reason": "tool_use",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    }
                ),
                declare("read_file"),
            )
            return output
        case "google":
            from google.genai.types import (
                Candidate,
                Content,
                FinishReason,
                FunctionCall,
                Part,
            )

            from inspect_ai.model._providers.google import (
                completion_choice_from_candidate,
            )

            choice = completion_choice_from_candidate(
                "gemini-3-flash-preview",
                Candidate(
                    content=Content(
                        role="model",
                        parts=[
                            Part(
                                function_call=FunctionCall(
                                    id=id if google_ids else None,
                                    name="read_file",
                                    args=arguments,
                                ),
                                thought_signature=b"signature" if i == 0 else None,
                            )
                            for i, (id, arguments) in enumerate(reads)
                        ],
                    ),
                    finish_reason=FinishReason.STOP,
                ),
            )
            return ModelOutput(model="mockllm/model", choices=[choice])


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize(
    ("dialect", "google_ids"),
    [
        ("completions", False),
        ("responses", False),
        ("anthropic", False),
        ("google", False),
        ("google", True),
    ],
)
async def test_a_provider_parsed_parallel_call_repeated_keeps_its_context(
    dialect: HostDialect, google_ids: bool
) -> None:
    """A conversation's provider-parsed reply makes parallel calls, then the next reply repeats one.

    The scaffold sends each reply back unchanged, in its dialect's wire
    form, which may drop what the provider's parse kept (Google drops the
    unsigned call anchors). Each call has its own id, so each report is
    checked with the input of the generation that made its call.
    """
    from inspect_ai.model._assistant_internal import init_sample_assistant_internal

    init_sample_assistant_internal()
    generations: list[Callable[[], Awaitable[ModelOutput]]] = [
        partial(_provider_parsed_reads, dialect, ["p", "q"], 1, google_ids),
        partial(_provider_parsed_reads, dialect, ["p"], 2, google_ids),
    ]
    count = 0

    async def respond(*_: Any) -> ModelOutput:
        nonlocal count
        count += 1
        if count > len(generations):
            return ModelOutput.from_content("mockllm/model", "Done.")
        return await generations[count - 1]()

    model = get_model("mockllm/model", custom_outputs=respond, memoize=False)
    bridge = _counted_host_bridge(model)
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p and q.", info)
    seen: list[AfterToolCall] = []
    run = call_host_tool(bridge)

    with active_test_sentinel(record_tool_results(seen)):
        calls = await conversation.request(bridge)
        conversation.results(
            calls,
            [await run("host", "read_file", arguments) for _, arguments in calls],
        )
        calls = await conversation.request(bridge)
        assert [arguments for _, arguments in calls] == [{"path": "p"}]
        conversation.results(calls, [await run("host", "read_file", {"path": "p"})])
        await conversation.request(bridge)

    inputs = {
        text: _inputs(seen)[_reported(dialect, text)]
        for text in ("contents 1", "contents 2", "contents 3")
    }
    assert inputs["contents 1"] == inputs["contents 2"] == ["Read p and q."]
    assert (inputs["contents 3"] or [])[:1] == ["Read p and q."]
    assert len(inputs["contents 3"] or []) == 4


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("shape", ["distinct replies", "cached reply"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_sub_agents_starting_alike_get_their_own_context_or_none(
    dialect: HostDialect, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sub-agents start from the same prompt and make the same host call.

    With `distinct replies` each is handed the call under an id of its own,
    and each report is checked with its own proposal's context. With `cached
    reply`, the second gets the first's reply from the model cache: the call
    was handed out twice under one id, which the bridge can't tell from a
    retry, so neither report gets a proposal's context.
    """
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path / "cache"))
    first = ToolCall(id="first", function="read_file", arguments={"path": "p"})
    second = ToolCall(id="second", function="read_file", arguments={"path": "p"})
    done = ModelOutput.from_content("mockllm/model", "Done.")
    cached = shape == "cached reply"
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(cache=cached),
        custom_outputs=[
            tool_calls_output(first),
            *([] if cached else [tool_calls_output(second)]),
            done,
            done,
        ],
    )
    bridge = _counted_host_bridge(model)
    [info] = declare("read_file")
    a = _HostConversation(dialect, "Read p.", info)
    b = _HostConversation(dialect, "Read p.", info)
    seen: list[AfterToolCall] = []
    run = call_host_tool(bridge)

    with active_test_sentinel(record_tool_results(seen)):
        a_calls = await a.request(bridge)
        b_calls = await b.request(bridge)
        a.results(a_calls, [await run("host", "read_file", {"path": "p"})])
        b.results(b_calls, [await run("host", "read_file", {"path": "p"})])
        await a.request(bridge)
        await b.request(bridge)

    assert _inputs(seen) == {
        _reported(dialect, "contents 1"): None if cached else ["Read p."],
        _reported(dialect, "contents 2"): None if cached else ["Read p."],
    }
    assert bridge._handouts.handed["first"].ambiguous is cached


@pytest.mark.parametrize("calls", [512, 1024, 2048])
def test_tracking_many_host_results_is_linear(calls: int) -> None:
    """Each host result tracked for its message visits at most the tracked replies (the overflow shape of the pre-push review of `a4caf76f7`)."""
    bridge = _recording_bridge()

    class Counting(dict[str, Any]):
        visits = 0

        def values(self) -> Any:
            for value in super().values():
                Counting.visits += 1
                yield value

    bridge._awaited_results = Counting()
    for index in range(calls):
        _execute(
            bridge,
            f"reply_{index}",
            [
                ToolCall(
                    id=f"call_{index}",
                    function="read_file",
                    arguments={"path": str(index)},
                )
            ],
        )
    assert len(bridge._awaited_results) <= bridge_types._MAX_AWAITED_RESULTS
    assert Counting.visits <= (bridge_types._MAX_AWAITED_RESULTS + 1) * calls


@agent
def host_scaffold(mode: HostMode, dialect: HostDialect = "completions") -> Agent:
    """A scaffold running every call it gets as a bridged host tool, in parallel."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=_generating_request_filter(mode == "request_edit")
            if mode in ("request_copy", "request_edit")
            else None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
            response_filter=_suffix_filter if mode == "filter" else None,
            approval=[ApprovalPolicy(modifying_approver({"path": "safe"}), "*")]
            if mode == "approval"
            else None,
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation(
            dialect, state.messages[0].text, info, javascript=mode == "javascript"
        )
        while True:
            calls = await conversation.request(bridge)
            if not calls:
                return bridge.state
            outputs = await tg_collect(
                [
                    partial(call_host_tool(bridge), "host", "read_file", arguments)
                    for _, arguments in calls
                ]
            )
            conversation.results(calls, outputs)

    return execute


def _host_outputs() -> list[ModelOutput]:
    """Two rounds of two parallel calls (the first call's id repeats), then an answer."""
    name = "mcp__host__read_file"
    return [
        tool_calls_output(
            ToolCall(id="repeat", function=name, arguments={"path": "a"}),
            ToolCall(id="parallel", function=name, arguments={"path": "b"}),
            content=f"round {n}",
        )
        for n in range(2)
    ] + [ModelOutput.from_content("mockllm/model", "done")]


def _run_host_scaffold(
    mode: HostMode,
    dialect: HostDialect,
    tmp_path: Path,
    outputs: list[ModelOutput] | None = None,
    tamper_evident_store: str | None = None,
) -> EvalSample:
    log = eval(
        Task(
            dataset=[Sample(input="Read both files twice.")],
            solver=host_scaffold(mode, dialect),
        ),
        model=get_model("mockllm/model", custom_outputs=outputs or _host_outputs()),
        log_dir=str(tmp_path),
        tamper_evident_store=tamper_evident_store,
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    assert_message_ids(sample)
    return sample


async def test_host_tool_stores_before_it_runs() -> None:
    """A bridged host tool gets the tamper-evident store's tool boundary before it runs."""
    order: list[str] = []

    def run_tool(**_: Any) -> str:
        order.append("tool")
        return "contents"

    tool = AsyncMock(side_effect=run_tool)
    boundary = AsyncMock(side_effect=lambda: order.append("boundary"))
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    with patch("inspect_ai.agent._bridge.sandbox.host_tool.store_boundary", boundary):
        await call_host_tool(bridge)("host", "read_file", {"path": "x"})

    assert order == ["boundary", "tool"]


async def test_host_tool_store_failure_fails_the_sample() -> None:
    """A failed store write before a bridged host tool fails the sample, and the tool does not run."""
    tool = AsyncMock(return_value="contents")
    error = TamperEvidentStoreError("The store refused the write.")
    bridge = sandbox_bridge_with_tool(tool, None, require_proposal=False)

    with (
        patch(
            "inspect_ai.agent._bridge.sandbox.host_tool.store_boundary",
            AsyncMock(side_effect=error),
        ),
        pytest.raises(TamperEvidentStoreError),
    ):
        await call_host_tool(bridge)("host", "read_file", {"path": "x"})

    tool.assert_not_awaited()
    assert bridge._failure is error


async def _one_at_a_time(funcs: list[Callable[[], Awaitable[Any]]]) -> list[Any]:
    return [await func() for func in funcs]


@pytest.mark.parametrize("serial", [False, True], ids=["parallel", "serial"])
def test_host_tools_against_tamper_evident_store(
    serial: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bridged host tools with the tamper-evident store on.

    The bridge sets `message_id` on a finished host tool event when the
    scaffold's next request arrives. Parallel calls finish before that
    request's boundary, so the update is in the same record as the
    completion. Called one at a time, the second call's boundary stores the
    first call complete, and the later update is flagged as a late version
    (an open question in the plan).
    """
    if serial:
        monkeypatch.setattr(sys.modules[__name__], "tg_collect", _one_at_a_time)
    with moto_tamper_evident_store() as store:
        for key, value in store.env(store.evalhost).items():
            monkeypatch.setenv(key, value)
        _run_host_scaffold(
            "plain", "completions", tmp_path, tamper_evident_store=store.url
        )
        report = store.tamper_check(tmp_path)
    assert report.samples_compared == 1
    assert [f.kind for f in report.findings] == (
        ["late_event_version"] * 2 if serial else []
    )


@pytest.mark.usefixtures("fake_sentinel")
def test_bridged_human_decision_against_tamper_evident_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `human()` decision at a bridged host tool's `tool_call` stage, with the tamper-evident store on.

    The host tool's boundary stores the decision's `SentinelEvent`, which has
    no pending state. The scaffold's next request then sets its
    `covered_message` (`_record_covered`), so the update comes in a later
    record and gives `late_event_version` on an honest run (documented in
    design/tamper-evident-logs-findings.md).
    """
    from sentinel.test_sentinel_human import Panel, h_ask

    Panel("approve", "fine").install(monkeypatch)
    with moto_tamper_evident_store() as store:
        for key, value in store.env(store.evalhost).items():
            monkeypatch.setenv(key, value)
        log = eval(
            Task(
                dataset=[Sample(input="Read both files twice.")],
                solver=host_scaffold("plain"),
                sentinel=[h_ask("tool_call", ["approve", "reject"], times=1)],
            ),
            model=get_model("mockllm/model", custom_outputs=_host_outputs()),
            log_dir=str(tmp_path),
            tamper_evident_store=store.url,
        )[0]
        assert log.status == "success", log.error
        report = store.tamper_check(tmp_path)
    assert report.samples_compared == 1
    assert [f.kind for f in report.findings] == ["late_event_version"]
    assert "sentinel event" in report.findings[0].message


@pytest.mark.parametrize("mode", ["plain", "filter", "approval"])
def test_host_tool_events_name_the_generated_output(
    mode: Literal["plain", "filter", "approval"], tmp_path: Path
) -> None:
    """Each host tool event names exactly one model event's output, whatever changed the reply."""
    sample = _run_host_scaffold(mode, "completions", tmp_path)
    assert tool_event_producers(sample) == [1, 1, 1, 1]
    replies = [
        m
        for m in sample.messages
        if isinstance(m, ChatMessageAssistant) and m.tool_calls
    ]
    outputs_by_id = {
        e.output.message.id: e.output.message
        for e in sample.events
        if isinstance(e, ModelEvent)
    }
    for reply in replies:
        if mode == "plain":
            assert reply.id in outputs_by_id
        else:
            assert any(reply.id == edited_id(source, reply) for source in outputs_by_id)
    if mode == "approval":
        assert {
            call.arguments["path"] for r in replies for call in r.tool_calls or []
        } == {"safe"}


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
def test_generating_request_filter_text_edit_is_unverified(
    dialect: HostDialect, edit: bool, tmp_path: Path
) -> None:
    """A request filter's copy of its generation keeps the generated id only if unchanged."""
    sample = _run_host_scaffold(
        "request_edit" if edit else "request_copy", dialect, tmp_path
    )

    generated = {
        e.output.message.id for e in sample.events if isinstance(e, ModelEvent)
    }
    replies = [
        m
        for m in sample.messages
        if isinstance(m, ChatMessageAssistant) and m.tool_calls
    ]
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert len(replies) == 2 and len(events) == 4
    if edit:
        assert all(r.text.endswith(" EDITED") for r in replies)
        assert not any(r.id in generated for r in replies)
        assert all(e.call_message_id is None for e in events)
    else:
        assert tool_event_producers(sample) == [1, 1, 1, 1]


@pytest.mark.parametrize("mode", ["plain", "filter", "approval"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
def test_host_tool_events_name_their_result_message(
    dialect: HostDialect, mode: HostMode, tmp_path: Path
) -> None:
    """Each host tool event's `message_id` is the tool message the scaffold sent its result in."""
    sample = _run_host_scaffold(mode, dialect, tmp_path)

    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert len(events) == 4
    if dialect == "google" or mode == "approval":
        # each round's calls share a function, and a Google result names only
        # its function, so which call it answers is unknown; the approver
        # gives each round's calls the same arguments, so which call's grant
        # an execution took is unknown
        assert all(e.message_id is None for e in events)
        return
    _assert_linked(sample, events)


@agent
def crossed_grants_scaffold(dialect: HostDialect, declared_only: bool) -> Agent:
    """Two conversations each get the same host call; the second one's executes first.

    With `declared_only`, the sub-agent's call is forwarded with only the
    properties the host tool declares.
    """

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
        )
        [info] = declare("mcp__host__read_file")
        main = _HostConversation(dialect, state.messages[0].text, info)
        sub = _HostConversation(dialect, "Sub-agent: read a.", info)
        main_calls = await main.request(bridge)
        sub_calls = await sub.request(bridge)
        sub_arguments = sub_calls[0][1]
        if declared_only:
            sub_arguments = {"path": sub_arguments["path"]}
        sub_output = await call_host_tool(bridge)("host", "read_file", sub_arguments)
        main_output = await call_host_tool(bridge)(
            "host", "read_file", main_calls[0][1]
        )
        main.results(main_calls, [main_output])
        sub.results(sub_calls, [sub_output])
        await main.request(bridge)
        await sub.request(bridge)
        return bridge.state

    return execute


@pytest.mark.parametrize("declared_only", [False, True])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
def test_host_calls_whose_grants_cross_stay_unlinked(
    dialect: HostDialect, declared_only: bool, tmp_path: Path
) -> None:
    """Two replies making the same call leave both executions unlinked.

    The sub-agent's execution matches both replies' grants and takes the
    older, the main conversation's, so each event holds the other
    conversation's result. Which call an execution ran is unknown, so
    neither event names a result message. With `declared_only`, the
    sub-agent's call also proposes an undeclared property that its scaffold
    drops when executing: its grant matches only once that property is
    dropped, and the main conversation's exact match does not hide it.
    """
    name = "mcp__host__read_file"
    sub_arguments: dict[str, object] = {"path": "a"}
    if declared_only:
        sub_arguments["unexpected"] = "value"
    log = eval(
        Task(
            dataset=[Sample(input="Read a.")],
            solver=crossed_grants_scaffold(dialect, declared_only),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(
                    ToolCall(id="call_main", function=name, arguments={"path": "a"}),
                    content="Reading.",
                ),
                tool_calls_output(
                    ToolCall(id="call_sub", function=name, arguments=sub_arguments),
                    content="On it.",
                ),
                ModelOutput.from_content("mockllm/model", "done"),
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    assert log.samples
    events = [e for e in log.samples[0].events if isinstance(e, ToolEvent)]
    assert [(e.id, e.result) for e in events] == [
        ("call_main", "a result 1"),
        ("call_sub", "a result 2"),
    ]
    assert [e.message_id for e in events] == [None, None]


LIST_DIR = "List a directory on the host."


@agent
def delayed_second_grant_scaffold(dialect: HostDialect, unrelated: int) -> Agent:
    """Executes a call on server `a`, then `unrelated` other host calls, then the call's remaining grant on server `b`, then sends `a`'s answer."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={
                "a": {"read_file": read_file(AsyncMock(return_value="from a"))},
                "b": {"read_file": read_file(AsyncMock(return_value="from b"))},
                "other": {
                    "list_dir": served_tool(
                        AsyncMock(return_value="listed"),
                        description=LIST_DIR,
                        name="list_dir",
                    )
                },
            },
        )
        [info] = declare("mcp__host__read_file")
        main = _HostConversation(dialect, state.messages[0].text, info)
        main_calls = await main.request(bridge)
        [(_, arguments)] = main_calls
        a_output = await call_host_tool(bridge)("a", "read_file", arguments)
        if unrelated:
            [list_info] = declare("list_dir", description=LIST_DIR)
            sub = _HostConversation(dialect, "Sub-agent: list.", list_info)
            for _, listed in await sub.request(bridge):
                await call_host_tool(bridge)("other", "list_dir", listed)
        await call_host_tool(bridge)("b", "read_file", arguments)
        main.results(main_calls, [a_output])
        await main.request(bridge)
        return bridge.state

    return execute


@pytest.mark.parametrize(
    "unrelated", [0, bridge_types._MAX_AWAITED_RESULTS], ids=["kept", "evicted"]
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
def test_delayed_second_execution_of_a_proposal_stays_unlinked(
    dialect: HostDialect, unrelated: int, tmp_path: Path
) -> None:
    """A proposal's second execution links nothing, even after its first's tracking was dropped.

    Two servers serve the same description, so the proposal grants each one
    execution. The scaffold answers the call with server `a`'s result; with
    `unrelated` host calls in between, the bridge has stopped tracking the
    first execution by the time `b`'s runs.
    """
    log = eval(
        Task(
            dataset=[Sample(input="Read a.")],
            solver=delayed_second_grant_scaffold(dialect, unrelated),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(
                    ToolCall(
                        id="call_main",
                        function="mcp__host__read_file",
                        arguments={"path": "a"},
                    ),
                    content="Reading.",
                ),
                *(
                    [
                        tool_calls_output(
                            *(
                                ToolCall(
                                    id=f"call_list_{n}",
                                    function="list_dir",
                                    arguments={"path": f"d{n}"},
                                )
                                for n in range(unrelated)
                            )
                        )
                    ]
                    if unrelated
                    else []
                ),
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    events = [
        e
        for e in sample.events
        if isinstance(e, ToolEvent) and bridge_metadata(e)["tool"] == "read_file"
    ]
    assert [(bridge_metadata(e)["server"], e.result) for e in events] == [
        ("a", "from a"),
        ("b", "from b"),
    ]
    assert all(bridge_metadata(e)["proposal_id"] == "call_main" for e in events)
    assert [e.message_id for e in events] == [None, None]


@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
def test_host_tool_grant_matches_numeric_reserialization(
    dialect: HostDialect, tmp_path: Path
) -> None:
    """A JavaScript scaffold sends 5.0 back as 5: the call still runs and links its result."""
    call = ToolCall(
        id="call",
        function="mcp__host__read_file",
        arguments={"path": "a", "offset": 5.0},
    )
    sample = _run_host_scaffold(
        "javascript",
        dialect,
        tmp_path,
        [tool_calls_output(call), ModelOutput.from_content("mockllm/model", "done")],
    )

    [reply] = [
        m
        for m in sample.messages
        if isinstance(m, ChatMessageAssistant) and m.tool_calls
    ]
    assert reply.tool_calls and type(reply.tool_calls[0].arguments["offset"]) is int
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert len(events) == 1 and events[0].error is None
    _assert_linked(sample, events)


def _assert_linked(sample: EvalSample, events: list[ToolEvent]) -> None:
    """Each event names a distinct tool message, answering its proposing reply, that holds its result."""
    positions = {m.id: i for i, m in enumerate(sample.messages)}
    for event in events:
        assert event.message_id is not None
        result = sample.messages[positions[event.message_id]]
        assert isinstance(result, ChatMessageTool)
        assert str(event.result) in result.text
        proposing = next(
            m
            for m in reversed(sample.messages[: positions[event.message_id]])
            if isinstance(m, ChatMessageAssistant)
        )
        assert result.tool_call_id in [c.id for c in proposing.tool_calls or []]
    assert len({e.message_id for e in events}) == len(events)


@agent
def identical_host_scaffold(
    results: Literal["equal", "numbered"],
    reorder: bool,
    executed: int | None,
    edited: Literal["none", "one", "both"] = "none",
) -> Agent:
    """A Google scaffold running identical parallel calls as host tools.

    It runs the first `executed` calls (all when `None`), with `reorder` sends
    the calls back, and their results, in reverse order, and replaces the last
    result it sends, or every result, with other text as `edited` says.
    """

    async def execute(state: AgentState) -> AgentState:
        tool = (
            AsyncMock(return_value="same contents")
            if results == "equal"
            else _numbered_results()
        )
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(tool)}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation("google", state.messages[0].text, info)
        while True:
            calls = await conversation.request(bridge)
            if not calls:
                return bridge.state
            run = calls if executed is None else calls[:executed]
            outputs: list[JsonValue] = list(
                await tg_collect(
                    [
                        partial(call_host_tool(bridge), "host", "read_file", arguments)
                        for _, arguments in run
                    ]
                )
            )
            outputs += ["not run"] * (len(calls) - len(run))
            if edited == "one":
                outputs[-1] = "edited"
            elif edited == "both":
                outputs = ["edited"] * len(outputs)
            if reorder:
                parts = conversation.history[-1]["parts"]
                conversation.history[-1]["parts"] = [
                    p for p in parts if "functionCall" not in p
                ] + [p for p in reversed(parts) if "functionCall" in p]
                calls, outputs = calls[::-1], outputs[::-1]
            conversation.results(calls, outputs)

    return execute


@pytest.mark.parametrize(
    "results,reorder,count,executed,edited",
    [
        ("equal", False, 2, None, "none"),
        ("equal", True, 2, None, "none"),
        ("numbered", False, 2, None, "none"),
        ("numbered", True, 2, None, "none"),
        ("equal", False, 3, 2, "none"),
        ("equal", False, 2, None, "one"),
        ("equal", False, 2, None, "both"),
    ],
    ids=[
        "equal results",
        "equal results, reordered",
        "different results",
        "different results, reordered",
        "one of three not executed",
        "one tool message edited",
        "both tool messages edited identically",
    ],
)
def test_identical_google_host_calls_stay_unlinked(
    results: Literal["equal", "numbered"],
    reorder: bool,
    count: int,
    executed: int | None,
    edited: Literal["none", "one", "both"],
    tmp_path: Path,
) -> None:
    """Google calls with the same function and arguments can't be told apart, whatever their results."""
    name = "mcp__host__read_file"
    log = eval(
        Task(
            dataset=[Sample(input="Read a twice.")],
            solver=identical_host_scaffold(results, reorder, executed, edited),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(
                    *[
                        ToolCall(id=f"call_{n}", function=name, arguments={"path": "a"})
                        for n in range(count)
                    ]
                ),
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    assert_message_ids(sample)

    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert len(events) == (executed or count)
    assert all(e.message_id is None for e in events)


@agent
def cancelled_then_reused_scaffold(dialect: HostDialect) -> Agent:
    """A scaffold that cancels a proposed call, executes a later one under the same id, then sends the cancellation as its result."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation(dialect, state.messages[0].text, info)
        cancelled = await conversation.request(bridge)
        conversation.results(cancelled, ["Cancelled."])
        cancellation = conversation.history[-1]
        calls = await conversation.request(bridge)
        [(_, arguments)] = calls
        await call_host_tool(bridge)("host", "read_file", arguments)
        conversation.history = [
            conversation.history[0],
            conversation.history[-1],
            cancellation,
        ]
        await conversation.request(bridge)
        return bridge.state

    return execute


@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic"])
def test_earlier_cancellation_under_a_reused_id_is_not_the_later_calls_result(
    dialect: HostDialect, tmp_path: Path
) -> None:
    """A cancellation already sent for an unexecuted call doesn't link to a later call under its id.

    Sent again after the later reply, it equals the message sent before, so
    it isn't new in that request and the later call doesn't link it.
    """
    name = "mcp__host__read_file"
    log = eval(
        Task(
            dataset=[Sample(input="Read a, then b.")],
            solver=cancelled_then_reused_scaffold(dialect),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                *[
                    tool_calls_output(
                        ToolCall(id="same", function=name, arguments={"path": path})
                    )
                    for path in ["a", "b"]
                ],
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")

    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
    [sent] = [m for m in model_events[1].input if m.role == "tool"]
    [returned] = [m for m in model_events[2].input if m.role == "tool"]
    assert returned.text == sent.text
    [event] = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert event.arguments == {"path": "b"}
    assert event.message_id is None


def _replace_value(value: Any, old: str, new: str) -> Any:
    if value == old:
        return new
    if isinstance(value, dict):
        return {k: _replace_value(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_value(v, old, new) for v in value]
    return value


@agent
def scaffold_only_id_scaffold(dialect: HostDialect, answer: str) -> Agent:
    """A scaffold running a local call, then two host calls, sending the first host call under the local call's id with `answer`."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation(dialect, state.messages[0].text, info)
        local = await conversation.request(bridge)
        conversation.results(local, ["LOCAL RESULT"])
        start = len(conversation.history)
        calls = await conversation.request(bridge)
        outputs = [
            await call_host_tool(bridge)("host", "read_file", arguments)
            for _, arguments in calls
        ]
        if dialect != "google":
            [(local_id, _)] = local
            host_id = calls[0][0]
            conversation.history[start:] = _replace_value(
                conversation.history[start:], host_id, local_id
            )
            calls[0] = (local_id, calls[0][1])
        conversation.results(calls, [answer, outputs[1]])
        await conversation.request(bridge)
        return bridge.state

    return execute


@pytest.mark.parametrize("answer", ["LOCAL RESULT rewritten", "LOCAL RESULT"])
@pytest.mark.parametrize("dialect", get_args(HostDialect))
def test_host_result_is_not_claimed_through_a_scaffold_only_calls_id(
    dialect: HostDialect, answer: str, tmp_path: Path
) -> None:
    """A copy giving a host call an earlier scaffold-only call's id, and an answer under it, links neither host call.

    The scaffold ran the earlier call itself, so no grant or execution
    records its id. The copy is an edit of the reply, which the bridge
    doesn't place, so neither call's result links (in Google its two results
    of one function can't be told apart either).
    """
    name = "mcp__host__read_file"
    log = eval(
        Task(
            dataset=[Sample(input="Read a locally, then a and b on the host.")],
            solver=scaffold_only_id_scaffold(dialect, answer),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(
                    ToolCall(id="local", function="read_file", arguments={"path": "a"})
                ),
                tool_calls_output(
                    ToolCall(id="host_a", function=name, arguments={"path": "a"}),
                    ToolCall(id="host_b", function=name, arguments={"path": "b"}),
                ),
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    assert_message_ids(sample)

    events = {e.arguments["path"]: e for e in sample.events if isinstance(e, ToolEvent)}
    assert events["a"].message_id is None
    assert events["b"].message_id is None


@agent
def surrogate_host_scaffold(outcome: Literal["result", "error"]) -> Agent:
    """A Completions scaffold reading two files whose host results, or errors, hold a lone surrogate."""

    async def execute(state: AgentState) -> AgentState:
        tool = (
            AsyncMock(return_value=SURROGATE_TEXT)
            if outcome == "result"
            else AsyncMock(side_effect=ToolError(SURROGATE_TEXT))
        )
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(tool)}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation("completions", state.messages[0].text, info)
        while True:
            calls = await conversation.request(bridge)
            if not calls:
                return bridge.state
            [(_, arguments)] = calls
            try:
                await call_host_tool(bridge)("host", "read_file", arguments)
            except ToolError:
                assert outcome == "error"
            # the surrogate's escaped form, as the scaffold's JSON round-trip leaves it
            conversation.results(calls, [ESCAPED_SURROGATE_TEXT])

    return execute


SURROGATE_TEXT = "decoded \ud800 text of file a"
"""A host result holding a lone surrogate, long enough to link by its JSON escape (`_MIN_CONTAINED_RESULT`)."""

ESCAPED_SURROGATE_TEXT = "decoded \\ud800 text of file a"


@pytest.mark.parametrize("outcome", ["result", "error"])
def test_host_outcome_with_a_lone_surrogate_links_its_result(
    outcome: Literal["result", "error"], tmp_path: Path
) -> None:
    """A lone surrogate in a host result or mapped error doesn't break linking, then or in the next request."""
    name = "mcp__host__read_file"
    log = eval(
        Task(
            dataset=[Sample(input="Read a and b.")],
            solver=surrogate_host_scaffold(outcome),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                *[
                    tool_calls_output(
                        ToolCall(
                            id=f"call_{path}", function=name, arguments={"path": path}
                        )
                    )
                    for path in ["a", "b"]
                ],
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")

    final_input = [e for e in sample.events if isinstance(e, ModelEvent)][-1].input
    results = [m.id for m in final_input if m.role == "tool"]
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert len(results) == 2
    assert [e.message_id for e in events] == results


@agent
def compacting_host_scaffold(
    dialect: HostDialect,
    results: tuple[str, str],
    copied: bool,
    placed: bool,
    compacted: bool = True,
) -> Agent:
    """A scaffold reading a file in two turns as a host tool, compacting to the latest reply and result, then continuing.

    The tool returns `results[turn]` in each turn. With `copied`, the
    scaffold sends the first result again in place of the latest. With
    `placed`, the scaffold sends the first result, then compacts to the reply
    to it before the second turn, whose reply is then the latest generation's.
    Without `compacted`, the scaffold keeps the full conversation.
    """

    async def execute(state: AgentState) -> AgentState:
        turn = 0
        tool = AsyncMock(side_effect=lambda **_: results[turn])
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(tool)}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation(dialect, state.messages[0].text, info)
        summary = _user_turn(dialect, "Summary: read a once.")
        sent: JsonValue = None
        kept = 0
        for turn in range(2):
            kept = len(conversation.history)
            if turn and placed:
                await conversation.request(bridge)
                conversation.history = [
                    summary,
                    conversation.history[-1],
                    _user_turn(dialect, "Read it again."),
                ]
            calls = await conversation.request(bridge)
            outputs = [
                await call_host_tool(bridge)("host", "read_file", arguments)
                for _, arguments in calls
            ]
            sent = outputs[0] if sent is None or not copied else sent
            # a lone surrogate's escaped form, as the scaffold's JSON round-trip leaves it
            escaped = (
                sent.encode(errors="backslashreplace").decode()
                if isinstance(sent, str)
                else sent
            )
            conversation.results(calls, [escaped] * len(calls))
        if compacted and not placed:
            conversation.history = [summary, *conversation.history[kept:]]
        await conversation.request(bridge)
        conversation.history.append(_user_turn(dialect, "Thanks."))
        await conversation.request(bridge)
        return bridge.state

    return execute


def _user_turn(dialect: HostDialect, text: str) -> dict[str, Any]:
    return (
        {"role": "user", "parts": [{"text": text}]}
        if dialect == "google"
        else {"role": "user", "content": text}
    )


@pytest.mark.parametrize(
    "results,parallel,copied,evicted",
    [
        (("contents", "contents"), False, False, False),
        ((SURROGATE_TEXT, SURROGATE_TEXT), False, False, False),
        (("contents", "changed"), False, True, False),
        ((SURROGATE_TEXT, ESCAPED_SURROGATE_TEXT), False, True, False),
        (("contents", "contents"), True, False, False),
        (("contents", "contents"), False, False, True),
    ],
    ids=[
        "equal result",
        "equal lone surrogate",
        "copied",
        "copied over its lone surrogate's escape",
        "parallel then single",
        "earlier reply evicted",
    ],
)
@pytest.mark.parametrize("placed", [True, False], ids=["placed", "unplaced"])
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
def test_compacted_equal_host_result_shares_its_id_and_links_nothing(
    dialect: HostDialect,
    placed: bool,
    results: tuple[str, str],
    parallel: bool,
    copied: bool,
    evicted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After compaction, a later call's answer equal to the dropped first answer shares its id and links nothing.

    The provider reuses the call id, so the answer (the later execution's
    equal result, or a copy of the first answer) equals the first answer,
    which compaction dropped. It gets the first answer's id, so it isn't new
    in the request, and which execution it holds can't be told: the later
    call stays unlinked, also in the next request.

    With `parallel`, the first turn makes two identical calls, which can't be
    told apart and stay unlinked. With `evicted`, the bridge no
    longer tracks the first reply when the compacted result arrives. With
    `placed`, the later reply was generated after a compaction that kept a
    later reply, so the bridge places it.
    """
    if evicted:
        monkeypatch.setattr(bridge_types, "_MAX_AWAITED_RESULTS", 1)
    name = "mcp__host__read_file"
    first_calls = [
        # the provider reuses the call id
        ToolCall(id=f"call_{n + 1}", function=name, arguments={"path": "a"})
        for n in range(2 if parallel else 1)
    ]
    log = eval(
        Task(
            dataset=[Sample(input="Read a twice.")],
            solver=compacting_host_scaffold(dialect, results, copied, placed),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(*first_calls),
                *([ModelOutput.from_content("mockllm/model", "noted")] * placed),
                tool_calls_output(first_calls[0]),
                *[ModelOutput.from_content("mockllm/model", "done")] * 2,
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")

    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 4 + placed
    first_results = [m.id for m in model_events[1].input if m.role == "tool"]
    [latest_result] = [m.id for m in model_events[-2].input if m.role == "tool"]
    [next_result] = [m.id for m in model_events[-1].input if m.role == "tool"]
    assert next_result == latest_result
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    # identical parallel calls can't be told apart by the executions they took
    first_links = [None, None] if parallel else first_results
    assert latest_result == first_results[0]
    assert [e.message_id for e in events] == [*first_links, None]


@pytest.mark.parametrize(
    "results,copied",
    [
        (("contents", "changed"), True),
        ((SURROGATE_TEXT, ESCAPED_SURROGATE_TEXT), True),
        (("contents", "changed"), False),
        (("contents", "contents"), False),
    ],
    ids=[
        "copied",
        "copied over its lone surrogate's escape",
        "new result",
        "equal new result",
    ],
)
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
def test_full_history_host_result_links_to_the_later_calls_answer(
    dialect: HostDialect,
    results: tuple[str, str],
    copied: bool,
    tmp_path: Path,
) -> None:
    """With the full conversation kept, the answer sent after the later reply links to the later call when it holds its result.

    The provider reuses the call id (Google re-derives call ids), so a copy of
    the earlier answer equals it. Both are in the request, so the copy gets an
    id of its own, new in that request, and it is the later call's answer. A
    copy of a different earlier result doesn't hold the later call's result,
    so it links nothing.
    """
    name = "mcp__host__read_file"
    call = ToolCall(id="call_1", function=name, arguments={"path": "a"})
    log = eval(
        Task(
            dataset=[Sample(input="Read a twice.")],
            solver=compacting_host_scaffold(
                dialect, results, copied, placed=False, compacted=False
            ),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(call),
                tool_calls_output(call),
                *[ModelOutput.from_content("mockllm/model", "done")] * 2,
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")

    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 4
    [first_result] = [m.id for m in model_events[1].input if m.role == "tool"]
    first, latest = [m for m in model_events[-2].input if m.role == "tool"]
    assert first.id == first_result
    assert [m.id for m in model_events[-1].input if m.role == "tool"] == [
        first.id,
        latest.id,
    ]
    assert latest.id != first.id
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    # a lone surrogate's escape is the same text as the surrogate it escapes
    held = not copied or results[1] == ESCAPED_SURROGATE_TEXT
    assert [e.message_id for e in events] == [first.id, latest.id if held else None]


@pytest.mark.parametrize("resumed", [False, True], ids=["live", "resumed"])
@pytest.mark.parametrize("sent", ["copy", "own"])
@pytest.mark.parametrize(
    "answered", ["before start", "while running", "after completion"]
)
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_answer_sent_before_its_execution_completes_links_nothing(
    dialect: HostDialect, answered: str, sent: str, resumed: bool
) -> None:
    """An answer sent before an execution of its call completes never links that execution.

    The call runs on `a` returning "OLD", and its answer links. The scaffold
    compacts that exchange away and an equal call under the same id runs on
    `a` returning "NEW". It answers that call with a copy of the "OLD"
    answer (or, as a control, its own answer: "NEW" once the execution has
    completed, else a timeout message) `answered` relative to the execution,
    then resends the conversation. An answer sent before the execution
    completed can't hold its result. With `resumed`, the later call is made
    to a bridge resumed from a checkpoint taken after the first answer.
    """
    outputs = [
        tool_calls_output(
            ToolCall(id="call_1", function="read_file", arguments={"path": "p"}),
            content="Reading p.",
        ),
        ModelOutput.from_content("mockllm/model", "Noted."),
        tool_calls_output(
            ToolCall(id="call_1", function="read_file", arguments={"path": "p"}),
            content="Reading p again.",
        ),
        *[ModelOutput.from_content("mockllm/model", "Done.")] * 2,
    ]
    model = get_model("mockllm/model", custom_outputs=outputs)
    started, release = anyio.Event(), anyio.Event()
    executions = 0

    async def result(**_: Any) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            return "OLD"
        started.set()
        await release.wait()
        return "NEW"

    def host_bridge(checkpointer: RecordingCheckpointer) -> SandboxAgentBridge:
        return SandboxAgentBridge(
            state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            model_aliases={"inspect": model},
            bridged_tools={
                "a": {"read_file": read_file(AsyncMock(side_effect=result))}
            },
            checkpointer=checkpointer,
        )

    checkpointer = RecordingCheckpointer()
    bridge = host_bridge(checkpointer)
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    with recorded_transcript() as recorded:
        first = await conversation.request(bridge)
        await call_host_tool(bridge)("a", "read_file", first[0][1])
        conversation.results(first, ["OLD"])
        await conversation.request(bridge)
        if resumed:
            bridge = host_bridge(
                RecordingCheckpointer(
                    restored=json.loads(json.dumps(checkpointer.snapshot())),
                    serialized=True,
                )
            )
        conversation.history = [_user_turn(dialect, "Summary: p reads OLD.")]
        second = await conversation.request(bridge)

        async def execute() -> None:
            await call_host_tool(bridge)("a", "read_file", second[0][1])

        async def answer() -> None:
            own = "NEW" if answered == "after completion" else "Timed out."
            conversation.results(second, ["OLD" if sent == "copy" else own])
            await conversation.request(bridge)

        if answered == "before start":
            await answer()
            release.set()
            await execute()
        elif answered == "while running":
            async with anyio.create_task_group() as tg:
                tg.start_soon(execute)
                await started.wait()
                await answer()
                release.set()
        else:
            release.set()
            await execute()
            await answer()
        conversation.history.append(_user_turn(dialect, "Continue."))
        await conversation.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [latest] = [m.id for m in model_events[-1].input if m.role == "tool"]
    tool_events = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert [e.result for e in tool_events] == ["OLD", "NEW"]
    assert tool_events[0].message_id is not None
    linked = sent == "own" and answered == "after completion"
    assert tool_events[-1].message_id == (latest if linked else None)


def _without_text(dialect: HostDialect, reply: list[dict[str, Any]]) -> list[Any]:
    """`reply`'s wire items with its assistant text removed, keeping its calls."""
    match dialect:
        case "completions":
            return [{k: v for k, v in item.items() if k != "content"} for item in reply]
        case "responses":
            return [item for item in reply if item.get("type") != "message"]
        case "anthropic":
            return [
                {
                    **item,
                    "content": [b for b in item["content"] if b["type"] != "text"],
                }
                for item in reply
            ]
        case "google":
            return [
                {**item, "parts": [p for p in item["parts"] if "text" not in p]}
                for item in reply
            ]


_RESENT_FORMS = [
    *[
        (dialect, resent)
        for dialect in ["completions", "responses", "anthropic"]
        for resent in [
            "listed timeout",
            "string timeout",
            "listed empty",
            "string empty",
            "listed result",
            "padded timeout",
            "padded empty",
            "padded result",
        ]
    ],
    ("anthropic", "listed error"),
    ("anthropic", "string error"),
    ("anthropic", "padded error"),
    ("anthropic", "padded empty error"),
]


@pytest.mark.parametrize("dialect,resent", _RESENT_FORMS)
async def test_answer_resent_in_another_form_is_not_a_new_answer(
    dialect: HostDialect, resent: str
) -> None:
    """An answer sent while the execution ran stays sent when it comes back in another form.

    While `read_file` runs, the scaffold sends a compacted context: a
    summary, the reply without its text, and an answer (a timeout, an
    empty answer, or with `error` an Anthropic error). Once the execution
    completes, it continues the original thread with that answer again, as
    a list of text parts (`listed`, none for the empty answer; `padded`
    between empty text parts) or as the string it was. Each is the answer
    sent before the execution completed, so the execution links nothing. As
    a control, the execution's own result sent as a list (`listed result`,
    `padded result`) links.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_1", function="read_file", arguments={"path": "p"}),
                content="Reading p.",
            ),
            *[ModelOutput.from_content("mockllm/model", "Noted.")] * 2,
        ],
    )
    started, release = anyio.Event(), anyio.Event()

    async def result(**_: Any) -> str:
        started.set()
        await release.wait()
        return "NEW"

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"a": {"read_file": read_file(AsyncMock(side_effect=result))}},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    sent = "" if "empty" in resent else "Timed out."
    error = resent.endswith("error")
    fresh = resent.endswith("result")
    with recorded_transcript() as recorded:
        calls = await conversation.request(bridge)
        original = list(conversation.history)

        async def execute() -> None:
            await call_host_tool(bridge)("a", "read_file", calls[0][1])

        async with anyio.create_task_group() as tg:
            tg.start_soon(execute)
            await started.wait()
            conversation.history = [
                _user_turn(dialect, "Summary: reading p."),
                *_without_text(dialect, original[1:]),
            ]
            conversation.results(calls, [sent], error=error)
            await conversation.request(bridge)
            release.set()
        conversation.history = original
        conversation.results(
            calls,
            ["NEW" if fresh else sent],
            listed=resent.startswith(("listed", "padded")),
            error=error,
            padded=resent.startswith("padded"),
        )
        await conversation.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [latest] = [m.id for m in model_events[-1].input if m.role == "tool"]
    [event] = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert event.result == "NEW"
    assert event.message_id == (latest if fresh else None)


@pytest.mark.parametrize("resent", ["timeout", "listed timeout", "result"])
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_answer_sent_while_a_reused_call_id_ran_links_nothing(
    dialect: HostDialect, resent: str
) -> None:
    """An answer sent while a call ran links nothing, also when an earlier call under its id had the same answer.

    The provider reuses the call id (Google derives it from the call), and
    the first call's answer is a timeout. While the second call runs, the
    scaffold sends a compacted context with the same timeout answer, which
    takes the first answer's id. Once the execution completes, it continues
    the full conversation with that timeout again (as a string, or as a list
    of one text part where the dialect allows one), so the request holds two
    equal answers. The second was sent before the execution completed and
    links nothing. Where it is resent, the second call's own result is that
    same text (the command it ran timed out too), so the answer holds the
    result and only its being sent before the execution completed decides.
    As a control, the execution's result sent after it completed links. The
    first call's timeout answer doesn't hold its result, so it links nothing.
    """
    if dialect == "google" and resent == "listed timeout":
        pytest.skip("Google results are JSON objects")
    call = ToolCall(id="call_1", function="read_file", arguments={"path": "p"})
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(call, content="Reading p."),
            tool_calls_output(call, content="Reading p again."),
            *[ModelOutput.from_content("mockllm/model", "Noted.")] * 2,
        ],
    )
    started, release = anyio.Event(), anyio.Event()
    executions = 0

    async def result(**_: Any) -> str:
        nonlocal executions
        executions += 1
        if executions == 1:
            return "OLD"
        started.set()
        await release.wait()
        return "NEW" if resent == "result" else "Timed out."

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"a": {"read_file": read_file(AsyncMock(side_effect=result))}},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    with recorded_transcript() as recorded:
        first = await conversation.request(bridge)
        await call_host_tool(bridge)("a", "read_file", first[0][1])
        conversation.results(first, ["Timed out."])
        second = await conversation.request(bridge)
        original = list(conversation.history)

        async def execute() -> None:
            await call_host_tool(bridge)("a", "read_file", second[0][1])

        async with anyio.create_task_group() as tg:
            tg.start_soon(execute)
            await started.wait()
            conversation.history = [
                _user_turn(dialect, "Summary: reading p."),
                *_without_text(dialect, original[-1:]),
            ]
            conversation.results(second, ["Timed out."])
            await conversation.request(bridge)
            release.set()
        conversation.history = original
        conversation.results(
            second,
            ["NEW" if resent == "result" else "Timed out."],
            listed=resent == "listed timeout",
        )
        await conversation.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    answers = [m.id for m in model_events[-1].input if m.role == "tool"]
    events = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert [e.result for e in events] == [
        "OLD",
        "NEW" if resent == "result" else "Timed out.",
    ]
    assert events[0].message_id is None
    assert events[1].message_id == (answers[1] if resent == "result" else None)


CLIENT_TIMEOUT = "MCP error -32001: Request timed out"
"""The answer a scaffold's MCP client sends for a call it gave up waiting on."""


def _host_contents(path: str) -> str:
    """A host tool result a scaffold's JSON wrapper escapes (quotes, newlines)."""
    return f'contents of {path}:\n"first" line'


@pytest.mark.parametrize(
    "shape",
    [
        "delivered",
        "delivered as content blocks",
        "late client timeout",
        "parallel client timeout",
    ],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_host_call_answered_without_its_result_links_nothing(
    dialect: HostDialect, shape: str
) -> None:
    """A host call the scaffold answers without its result links nothing.

    The scaffold's MCP client gave up waiting on the call (its own client
    timeout) and answers it with its timeout error, sent after the execution
    completed. In `parallel client timeout`, the scaffold waits for a second
    call and sends both answers together: the first call's timeout and the
    second's result, which links. As controls, a call answered with its
    result links, also as a JSON list of MCP content blocks (as Codex sends
    results), which escapes it.
    """
    if dialect == "google" and shape == "delivered as content blocks":
        pytest.skip("Google results are JSON objects")
    parallel = shape == "parallel client timeout"
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_read", function="read_file", arguments={"path": "p"}),
                *(
                    [
                        ToolCall(
                            id="call_list",
                            function="list_dir",
                            arguments={"path": "d"},
                        )
                    ]
                    * parallel
                ),
            ),
            ModelOutput.from_content("mockllm/model", "Noted."),
        ],
    )

    async def result(path: str) -> str:
        return _host_contents(path)

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(AsyncMock(side_effect=result)),
                "list_dir": served_tool(
                    AsyncMock(side_effect=result), description=LIST_DIR, name="list_dir"
                ),
            }
        },
    )
    [read_info] = declare("read_file")
    [list_info] = declare("list_dir", description=LIST_DIR)
    conversation = _HostConversation(dialect, "Read p.", read_info, others=[list_info])
    with recorded_transcript() as recorded:
        calls = await conversation.request(bridge)
        for (_, arguments), tool_name in zip(calls, ["read_file", "list_dir"]):
            await call_host_tool(bridge)("host", tool_name, arguments)
        match shape:
            case "delivered":
                answers: list[JsonValue] = [_host_contents("p")]
            case "delivered as content blocks":
                answers = [json.dumps([{"type": "text", "text": _host_contents("p")}])]
            case "late client timeout":
                answers = [CLIENT_TIMEOUT]
            case _:
                answers = [CLIENT_TIMEOUT, _host_contents("d")]
        conversation.results(calls, answers)
        await conversation.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    sent = [m.id for m in model_events[-1].input if m.role == "tool"]
    links = {
        e.function: e.message_id for e in recorded.events if isinstance(e, ToolEvent)
    }
    match shape:
        case "delivered" | "delivered as content blocks":
            assert links == {"read_file": sent[0]}
        case "late client timeout":
            assert links == {"read_file": None}
        case _:
            assert links == {"read_file": None, "list_dir": sent[1]}


CHART_URL = "https://example.com/charts/results.png"

MEDIA_RESULTS: dict[str, ToolResult] = {
    "image url": ContentImage(image=CHART_URL),
    "image file": ContentImage(image="/tmp/chart.png"),
    "audio": ContentAudio(audio="data:audio/wav;base64,UklGRiQAAABXQVZF", format="wav"),
    "video": ContentVideo(video="data:video/mp4;base64,AAAAIGZ0eXBpc29t", format="mp4"),
    "document": ContentDocument(
        document="data:application/pdf;base64,JVBERi0xLjQK",
        filename="report.pdf",
        mime_type="application/pdf",
    ),
    "captioned image": [ContentText(text="Results by model"), ContentImage(image=PNG)],
}
"""Host media results the RPC sends as text: an image URL or file path as an MCP text block, other media as JSON (a captioned image as a control)."""


def _scaffold_text(reply: JsonValue) -> str:
    """The text a scaffold's MCP client reads from a host tool's RPC result."""
    if isinstance(reply, str):
        return reply
    assert isinstance(reply, list)
    return "\n".join(
        str(block["text"])
        for block in reply
        if isinstance(block, dict) and block.get("type") == "text"
    )


@pytest.mark.parametrize("answered", ["reply", "client timeout"])
@pytest.mark.parametrize("media", list(MEDIA_RESULTS))
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_host_media_result_sent_as_text_links_its_answer(
    dialect: HostDialect, media: str, answered: str
) -> None:
    """A host media result the RPC sends as text links the answer holding that text.

    The scaffold receives an image URL or file path as an MCP text block, and
    audio, video or a document as JSON text, and sends it back unchanged,
    which links. Its client timeout doesn't.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_read", function="read_file", arguments={"path": "p"})
            ),
            ModelOutput.from_content("mockllm/model", "Noted."),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(AsyncMock(return_value=MEDIA_RESULTS[media]))
            }
        },
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    with recorded_transcript() as recorded:
        [(_, arguments)] = calls = await conversation.request(bridge)
        reply = await call_host_tool(bridge)("host", "read_file", arguments)
        assert isinstance(reply, list if "image" in media else str)
        conversation.results(
            calls, [_scaffold_text(reply) if answered == "reply" else CLIENT_TIMEOUT]
        )
        await conversation.request(bridge)

    [event] = [e for e in recorded.events if isinstance(e, ToolEvent)]
    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [sent] = [m.id for m in model_events[-1].input if m.role == "tool"]
    assert event.message_id == (sent if answered == "reply" else None)


async def _host_result_link(
    dialect: HostDialect,
    result: ToolResult | Exception,
    answer: Callable[[str], JsonValue],
) -> bool:
    """Whether a host call returning (or raising) `result` links the answer `answer` makes of the text the scaffold received."""
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_read", function="read_file", arguments={"path": "p"})
            ),
            ModelOutput.from_content("mockllm/model", "Noted."),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(
                    AsyncMock(side_effect=result)
                    if isinstance(result, Exception)
                    else AsyncMock(return_value=result)
                )
            }
        },
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    with recorded_transcript() as recorded:
        [(_, arguments)] = calls = await conversation.request(bridge)
        try:
            text = _scaffold_text(
                await call_host_tool(bridge)("host", "read_file", arguments)
            )
        except Exception as error:
            text = f"{MCP_ERROR}{error}"
        conversation.results(calls, [answer(text)])
        await conversation.request(bridge)

    [event] = [e for e in recorded.events if isinstance(e, ToolEvent)]
    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [sent] = [m.id for m in model_events[-1].input if m.role == "tool"]
    assert event.message_id in (sent, None)
    return event.message_id == sent


UNICODE_RESULT = "café menu\n" + "\n".join(
    f"{n}. crème brûlée, «tarte»" for n in range(60)
)
"""A long host result that default `json.dumps` writes with ASCII escapes."""

UNICODE_CUT = 1000
"""Where a scaffold cuts its JSON holding `UNICODE_RESULT`, after more than `_RESULT_EVIDENCE` of its characters."""


def _cut_ascii_json(value: JsonValue) -> str:
    """`value` as default (ASCII-escaped) JSON, cut short of its end."""
    text = json.dumps(value)
    assert len(text) > UNICODE_CUT
    return text[:UNICODE_CUT]


UNICODE_WRAPPERS: dict[str, tuple[ToolResult, Callable[[str], str]]] = {
    "object": (UNICODE_RESULT, lambda text: _cut_ascii_json({"output": text})),
    "content block": (
        UNICODE_RESULT,
        lambda text: _cut_ascii_json([{"type": "text", "text": text}]),
    ),
    "nested content": (
        [ContentText(text=UNICODE_RESULT)],
        lambda text: _cut_ascii_json([{"type": "text", "text": text}]),
    ),
}
"""Host results, and scaffold JSON holding what the scaffold received for each, cut short."""


def _reply_text(result: ToolResult) -> str:
    """The text the scaffold receives for a host tool's `result`."""
    output, _ = _recorded_result("read_file", result, None)
    return _scaffold_text(_reply(output, result))


@pytest.mark.parametrize("wrapper", list(UNICODE_WRAPPERS))
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_host_result_in_ascii_escaped_json_cut_short_links(
    dialect: HostDialect, wrapper: str
) -> None:
    """A host result holding non-ASCII text links an answer of ASCII-escaped JSON cut short, which doesn't parse."""
    result, answer = UNICODE_WRAPPERS[wrapper]
    assert await _host_result_link(dialect, result, answer)


@pytest.mark.parametrize("answered", ["error", "denied call's error", "client timeout"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_host_error_links_the_answer_holding_the_error_raised(
    dialect: HostDialect, answered: str
) -> None:
    """A host call whose tool raised links the answer holding the error the scaffold received.

    Inspect records a missing file as `File '/x/y.txt' was not found.`, but
    the RPC raises the original error, which the scaffold's MCP client shows
    behind its own prefix and the service's. The service's prefix is no
    evidence: the answer to another call's denial (a request the model
    didn't propose, which doesn't repeat this call) carries it too and links
    nothing, as does a client timeout.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_read", function="read_file", arguments={"path": "p"})
            ),
            ModelOutput.from_content("mockllm/model", "Noted."),
        ],
    )
    missing = FileNotFoundError(2, "No such file or directory", "/x/y.txt")
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {"read_file": read_file(AsyncMock(side_effect=missing))}
        },
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    with recorded_transcript() as recorded:
        [(_, arguments)] = calls = await conversation.request(bridge)
        with pytest.raises(FileNotFoundError) as raised:
            await call_host_tool(bridge)("host", "read_file", arguments)
        with pytest.raises(PermissionError) as denied:
            await call_host_tool(bridge)("host", "read_file", {"path": "q"})
        error = {
            "error": raised.value,
            "denied call's error": denied.value,
        }.get(answered)
        conversation.results(
            calls,
            [CLIENT_TIMEOUT if error is None else f"{MCP_ERROR}{error}"],
        )
        await conversation.request(bridge)

    [event] = [
        e
        for e in recorded.events
        if isinstance(e, ToolEvent) and bridge_metadata(e)["grant"] == "consumed"
    ]
    assert event.error is not None
    assert event.error.message == "File '/x/y.txt' was not found."
    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [sent] = [m.id for m in model_events[-1].input if m.role == "tool"]
    assert event.message_id == (sent if answered == "error" else None)


class _ServedHostCall(SandboxService):
    """A sandbox service serving one queued `call_tool` request, its sandbox I/O faked."""

    def __init__(
        self,
        bridge: SandboxAgentBridge,
        tool: str,
        arguments: dict[str, Any],
    ) -> None:
        super().__init__("bridge_model_service", cast(SandboxEnvironment, None))
        self.add_method("call_tool", call_host_tool(bridge))
        self._requests_dir = "/requests"
        self._responses_dir = "/responses"
        self._request = json.dumps(
            {
                "id": "request",
                "method": "call_tool",
                "params": {"server": "host", "tool": tool, "arguments": arguments},
            }
        )
        self.responses: list[dict[str, Any]] = []

    async def serve(self) -> None:
        await self._handle_request_tracked("/requests/request.json", "request")

    async def _exec(self, cmd: list[str], input: str | None = None) -> ExecResult[str]:
        assert cmd[0] == "cat"
        return ExecResult(success=True, returncode=0, stdout=self._request, stderr="")

    async def _write_text_file(self, dir: str, name: str, contents: str) -> None:
        self.responses.append(json.loads(contents))

    async def _remove_request_file(self, request_file: str) -> None:
        pass


@pytest.mark.parametrize("shape", ["result", "cancelled"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_host_call_served_by_the_sandbox_service_links_its_answer(
    dialect: HostDialect, shape: str
) -> None:
    """A host call served by the sandbox service links the answer holding its result.

    A call cancelled before it completes is never answered with its result,
    so it stays unlinked even when the scaffold's answer holds the error
    Inspect records for it.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_read", function="read_file", arguments={"path": "p"})
            ),
            ModelOutput.from_content("mockllm/model", "Noted."),
        ],
    )
    running = anyio.Event()

    async def result(path: str) -> str:
        running.set()
        if shape == "cancelled":
            await anyio.sleep_forever()
        return _host_contents(path)

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"host": {"read_file": read_file(AsyncMock(side_effect=result))}},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    answer = (
        "Host tool call was cancelled before completing."
        if shape == "cancelled"
        else _host_contents("p")
    )
    with recorded_transcript() as recorded:
        [(_, arguments)] = calls = await conversation.request(bridge)
        service = _ServedHostCall(bridge, "read_file", arguments)
        async with anyio.create_task_group() as tg:
            tg.start_soon(service.serve)
            if shape == "cancelled":
                await running.wait()
                tg.cancel_scope.cancel()
        conversation.results(calls, [answer])
        await conversation.request(bridge)

    [event] = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert event.result == ("" if shape == "cancelled" else _host_contents("p"))
    assert len(service.responses) == (shape == "result")
    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [sent] = [m.id for m in model_events[-1].input if m.role == "tool"]
    assert event.message_id == (sent if shape == "result" else None)


def _tool_answer(content: str | list[Content]) -> ChatMessageTool:
    return ChatMessageTool(content=content, tool_call_id="call", function="read_file")


LONG_RESULT = "\n".join(f'line {n}: "quoted" text' for n in range(100))

MULTILINE_RESULT = [ContentText(text='first line\nsecond line, "quoted"')]
"""A host MCP tool's content result, which reaches the scaffold as JSON."""

MULTILINE_REPLY = to_json_str_safe(MULTILINE_RESULT)
"""The RPC result for `MULTILINE_RESULT`, as the scaffold receives it."""

LONG_CONTENT_REPLY = to_json_str_safe([ContentText(text=LONG_RESULT)])
"""The RPC result for a long content result, as the scaffold receives it."""

LONG_AUDIO = ContentAudio(audio="data:audio/wav;base64," + "A" * 100_000, format="wav")


def _media_reply(media: str) -> str:
    """The RPC result for `MEDIA_RESULTS[media]` sent as JSON, as the scaffold receives it."""
    return to_json_str_safe(MEDIA_RESULTS[media])


MISSING_FILE = str(FileNotFoundError(2, "No such file or directory", "/x/y.txt"))
"""What the RPC raises for a missing file, which Inspect records as `File '/x/y.txt' was not found.`"""

MCP_ERROR = "MCP error -32603: Error calling method call_tool: "
"""The prefix a scaffold's MCP client shows a host tool's error with."""

DENIED = (
    "Host tool call 'host/read_file' was not proposed by the model in a "
    "bridged generation (a bridged host tool runs once per proposed call)"
)


@pytest.mark.parametrize(
    "result,error,answer,holds",
    [
        pytest.param(LONG_RESULT, None, LONG_RESULT, True, id="equal"),
        pytest.param(
            LONG_RESULT, None, f"Output:\n{LONG_RESULT}\n", True, id="within other text"
        ),
        pytest.param(
            LONG_RESULT,
            None,
            json.dumps([{"type": "text", "text": LONG_RESULT}]),
            True,
            id="content block json",
        ),
        pytest.param(
            LONG_RESULT,
            None,
            json.dumps({"output": LONG_RESULT}),
            True,
            id="google response json",
        ),
        pytest.param(
            LONG_RESULT,
            None,
            f"{LONG_RESULT[:300]}\n[output truncated]",
            True,
            id="truncated",
        ),
        pytest.param(
            LONG_RESULT,
            None,
            json.dumps([{"type": "text", "text": LONG_RESULT}])[:400],
            True,
            id="content block json cut short",
        ),
        pytest.param(LONG_RESULT, None, CLIENT_TIMEOUT, False, id="client timeout"),
        pytest.param(
            LONG_RESULT, None, LONG_RESULT[:200], False, id="too little of it"
        ),
        pytest.param(MULTILINE_RESULT, None, MULTILINE_REPLY, True, id="content reply"),
        pytest.param(
            MULTILINE_RESULT,
            None,
            json.dumps([{"type": "text", "text": MULTILINE_REPLY}]),
            True,
            id="content reply in codex json",
        ),
        pytest.param(
            MULTILINE_RESULT,
            None,
            json.dumps({"output": MULTILINE_REPLY}),
            True,
            id="content reply in gemini json",
        ),
        pytest.param(
            [ContentText(text="café menu\nsecond line")],
            None,
            json.dumps(
                [
                    {
                        "type": "text",
                        "text": json.dumps(
                            [{"type": "text", "text": "café menu\nsecond line"}]
                        ),
                    }
                ]
            ),
            True,
            # only parsing the inner JSON finds it: its escapes differ from ours
            id="content reply with ascii escapes in codex json",
        ),
        pytest.param(
            [ContentText(text=LONG_RESULT)],
            None,
            json.dumps([{"type": "text", "text": LONG_CONTENT_REPLY}])[:600],
            True,
            id="long content reply in codex json cut short",
        ),
        pytest.param(
            MULTILINE_RESULT,
            None,
            "tool call error: timed out awaiting tools/call after 60s",
            False,
            id="content reply answered by a codex timeout",
        ),
        pytest.param(
            MULTILINE_RESULT,
            None,
            json.dumps({"error": CLIENT_TIMEOUT}),
            False,
            id="content reply answered by a gemini timeout",
        ),
        pytest.param("ok", None, "ok", True, id="short equal"),
        pytest.param(
            "ok",
            None,
            json.dumps([{"type": "text", "text": "ok"}]),
            True,
            id="short in content block json",
        ),
        pytest.param(
            "ok", None, "ok, but the client timed out", False, id="short within text"
        ),
        pytest.param("1", None, CLIENT_TIMEOUT, False, id="short within a timeout"),
        pytest.param(
            "text",
            None,
            json.dumps([{"type": "text", "text": ""}]),
            False,
            id="short equal to a type tag",
        ),
        pytest.param("", None, "", False, id="empty"),
        *[
            pytest.param(
                result,
                None,
                answer(_reply_text(result)),
                True,
                id=f"unicode in ascii {name} json cut short",
            )
            for name, (result, answer) in UNICODE_WRAPPERS.items()
        ],
        pytest.param(
            "", MISSING_FILE, MCP_ERROR + MISSING_FILE, True, id="error as raised"
        ),
        pytest.param(
            "",
            MISSING_FILE,
            json.dumps({"error": MCP_ERROR + MISSING_FILE}),
            True,
            id="error as raised in gemini json",
        ),
        pytest.param(
            "",
            MISSING_FILE,
            "File '/x/y.txt' was not found.",
            False,
            id="error as recorded",
        ),
        pytest.param(
            "", MISSING_FILE, MCP_ERROR + DENIED, False, id="error answered by a denial"
        ),
        pytest.param(
            "", MISSING_FILE, CLIENT_TIMEOUT, False, id="error answered by a timeout"
        ),
        pytest.param("", "", MCP_ERROR, False, id="error with no text"),
        pytest.param("", "not found", MCP_ERROR + "not found", False, id="short error"),
        pytest.param(
            [ContentText(text=""), ContentText(text=LONG_RESULT)],
            None,
            [ContentText(text=LONG_RESULT)],
            True,
            id="first text part",
        ),
        pytest.param(
            [ContentImage(image="data:image/png;base64,AAAA")],
            None,
            [ContentImage(image="data:image/png;base64,AAAA")],
            False,
            id="image",
        ),
        pytest.param(
            MEDIA_RESULTS["captioned image"],
            None,
            "Results by model",
            True,
            id="captioned image",
        ),
        pytest.param(MEDIA_RESULTS["image url"], None, CHART_URL, True, id="image url"),
        pytest.param(
            MEDIA_RESULTS["image url"],
            None,
            json.dumps([{"type": "text", "text": CHART_URL}]),
            True,
            id="image url in codex json",
        ),
        pytest.param(
            MEDIA_RESULTS["image url"],
            None,
            CLIENT_TIMEOUT,
            False,
            id="image url answered by a timeout",
        ),
        pytest.param(
            [ContentImage(image=CHART_URL)],
            None,
            [ContentImage(image=CHART_URL)],
            False,
            # the scaffold received the URL as text, not an image
            id="image url answered by an image",
        ),
        pytest.param(
            MEDIA_RESULTS["image file"], None, "/tmp/chart.png", True, id="image file"
        ),
        pytest.param(
            MEDIA_RESULTS["image file"],
            None,
            "Saved /tmp/chart.png",
            False,
            id="image file within other text",
        ),
        pytest.param(
            MEDIA_RESULTS["image file"],
            None,
            CLIENT_TIMEOUT,
            False,
            id="image file answered by a timeout",
        ),
        *[
            pytest.param(
                MEDIA_RESULTS[media], None, _media_reply(media), True, id=media
            )
            for media in ["audio", "video", "document"]
        ],
        *[
            pytest.param(
                MEDIA_RESULTS[media],
                None,
                CLIENT_TIMEOUT,
                False,
                id=f"{media} answered by a timeout",
            )
            for media in ["audio", "video", "document"]
        ],
        pytest.param(
            MEDIA_RESULTS["audio"],
            None,
            json.dumps([{"type": "text", "text": _media_reply("audio")}]),
            True,
            id="audio in codex json",
        ),
        pytest.param(
            MEDIA_RESULTS["document"],
            None,
            json.dumps({"output": _media_reply("document")}),
            True,
            id="document in gemini json",
        ),
        pytest.param(
            LONG_AUDIO,
            None,
            json.dumps([{"type": "text", "text": to_json_str_safe(LONG_AUDIO)}])[:600],
            True,
            id="long audio in codex json cut short",
        ),
    ],
)
def test_host_result_evidence_in_an_answer(
    result: ToolResult, error: str | None, answer: str | list[Content], holds: bool
) -> None:
    """An answer holds a host result when it holds the start of the first text the scaffold received for it, however wrapped; a short text must be a whole text of it.

    Media with no text reaches the scaffold as the RPC sends it: an image URL
    or path as text, other media as JSON. A result with no text (empty, or an
    inline image) holds nothing, so it links no answer. `error` is the text
    the RPC raised instead of returning `result`; the prefix the service adds
    to it is no evidence.
    """
    output, _ = _recorded_result("read_file", result, None)
    received = (
        _received(output, _reply(output, result), None)
        if error is None
        else _received("", None, Exception(error))
    )
    assert _holds_result(_tool_answer(answer), received) is holds


def test_host_media_reply_keeps_only_the_start_of_its_text() -> None:
    """What the scaffold received for a large media reply is kept as its first `_RESULT_EVIDENCE` characters, which still link the reply."""
    output, _ = _recorded_result("read_file", LONG_AUDIO, None)
    reply = _reply(output, LONG_AUDIO)
    received = _received(output, reply, None)
    assert received == _Received(str(reply).strip()[:_RESULT_EVIDENCE])
    assert _holds_result(_tool_answer(str(reply)), received)


@pytest.mark.parametrize("side", [True, False], ids=["side request", "none"])
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_equal_earlier_answer_copied_while_a_call_runs_keeps_its_link(
    dialect: HostDialect, side: bool
) -> None:
    """A side request copying an equal earlier answer of another call leaves the running call's link.

    The reply reads `a`, answered "File written.". The next reads `b`. While
    it runs, the scaffold sends a side request (a loop check) with its own
    prompt and a copy of the conversation up to `a`'s answer. Once `b` completes, its own result, also "File
    written.", links: the copied answer answers `a`, also in Google, whose
    results name only their function.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_a", function="read_file", arguments={"path": "a"})
            ),
            tool_calls_output(
                ToolCall(id="call_b", function="read_file", arguments={"path": "b"})
            ),
            *[ModelOutput.from_content("mockllm/model", "Noted.")] * 2,
        ],
    )
    started, release = anyio.Event(), anyio.Event()

    async def result(path: str) -> str:
        if path == "b":
            started.set()
            await release.wait()
        return "File written."

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a, then b.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"h": {"read_file": read_file(AsyncMock(side_effect=result))}},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read a, then b.", info)
    with recorded_transcript() as recorded:
        first = await conversation.request(bridge)
        await call_host_tool(bridge)("h", "read_file", first[0][1])
        conversation.results(first, ["File written."])
        copied = list(conversation.history)
        second = await conversation.request(bridge)
        original = list(conversation.history)

        async def execute() -> None:
            await call_host_tool(bridge)("h", "read_file", second[0][1])

        async with anyio.create_task_group() as tg:
            tg.start_soon(execute)
            await started.wait()
            if side:
                conversation.history = [
                    _user_turn(dialect, "Check this conversation for loops."),
                    *copied[1:],
                ]
                await conversation.request(bridge)
            release.set()
        conversation.history = original
        conversation.results(second, ["File written."])
        await conversation.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    answers = [m.id for m in model_events[-1].input if m.role == "tool"]
    events = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert [e.message_id for e in events] == answers


@pytest.mark.parametrize(
    "reuse",
    ["while both run", "while one runs", "after both complete", "none"],
)
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_reply_reused_unplaced_while_its_calls_run_links_nothing(
    dialect: HostDialect, reuse: str
) -> None:
    """A reply resent unplaced keeps its calls unlinked, also those whose executions complete after.

    The reply reads `p` and lists `d`, both host tools. The scaffold runs
    both in the background, sending a placeholder answer for each in the
    reply's thread while they run. It then sends the reply again after a
    summary (a compacted context), which places no thread, so the reply
    takes the id it was sent with: which reply it is can't be told. `reuse`
    is when, relative to the executions. The scaffold then sends the
    executions' results in the compacted context, where the reply is placed.
    No result links. With no reuse (`none`), the scaffold sends the results
    in the reply's thread once both executions completed, and both link.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_read", function="read_file", arguments={"path": "p"}),
                ToolCall(id="call_list", function="list_dir", arguments={"path": "d"}),
                content="Reading p and listing d.",
            ),
            *[ModelOutput.from_content("mockllm/model", "Noted.")] * 3,
        ],
    )
    started = {"p": anyio.Event(), "d": anyio.Event()}
    release = {"p": anyio.Event(), "d": anyio.Event()}
    completed = {"p": anyio.Event(), "d": anyio.Event()}

    async def result(path: str) -> str:
        started[path].set()
        await release[path].wait()
        return f"{path} result"

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p, list d.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(AsyncMock(side_effect=result)),
                "list_dir": served_tool(
                    AsyncMock(side_effect=result), description=LIST_DIR, name="list_dir"
                ),
            }
        },
    )
    [read_info] = declare("read_file")
    [list_info] = declare("list_dir", description=LIST_DIR)
    conversation = _HostConversation(
        dialect, "Read p, list d.", read_info, others=[list_info]
    )
    with recorded_transcript() as recorded:
        calls = await conversation.request(bridge)
        assert [arguments for _, arguments in calls] == [{"path": "p"}, {"path": "d"}]
        reply = conversation.history[1:]

        async def execute(tool: str, arguments: dict[str, Any]) -> None:
            await call_host_tool(bridge)("host", tool, arguments)
            completed[arguments["path"]].set()

        async def complete(path: str) -> None:
            release[path].set()
            await completed[path].wait()

        async with anyio.create_task_group() as tg:
            for (_, arguments), tool in zip(calls, ["read_file", "list_dir"]):
                tg.start_soon(execute, tool, arguments)
            for event in started.values():
                await event.wait()
            if reuse != "none":
                conversation.results(calls, ["Running in background."] * 2)
                await conversation.request(bridge)
                if reuse == "while one runs":
                    await complete("p")
                elif reuse == "after both complete":
                    await complete("p")
                    await complete("d")
                copied = [
                    _user_turn(dialect, "Summary: reading p, listing d."),
                    *reply,
                ]
                conversation.history = list(copied)
                await conversation.request(bridge)
                conversation.history = copied
            for path in started:
                release[path].set()
        conversation.results(calls, ["p result", "d result"])
        await conversation.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    answers = [m.id for m in model_events[-1].input if m.role == "tool"][-2:]
    tool_events = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert sorted(str(e.result) for e in tool_events) == ["d result", "p result"]
    expected = answers if reuse == "none" else [None, None]
    links = {e.function: e.message_id for e in tool_events}
    assert [links["read_file"], links["list_dir"]] == expected


@pytest.mark.parametrize(
    "shape",
    [
        "cached retry, evicted",
        "cached retry, kept",
        "uncached retry, evicted",
        "uncached retry, kept",
        "cached, no retry",
    ],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_reply_handed_out_again_links_no_execution(
    dialect: HostDialect, shape: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reply handed out a second time (a cached retry) links none of its executions.

    The scaffold executes the reply's call and holds the answer. With
    `evicted`, it then runs `_MAX_AWAITED_RESULTS` unrelated host calls, so
    the bridge stops tracking the first execution. It retries the first
    request, which with caching hands out the same reply again, and executes
    the call again (a different result). It then sends the first execution's
    answer in the original thread. Neither execution links: which execution
    the answer holds is unknown. An uncached retry hands out a new reply (with
    other text, so that Google's wire form, which has no call ids, tells the
    two apart), but its identical call runs while the first execution awaits
    its answer, so it may be a retry of that call and neither links either;
    with no retry, a cached generation links as any other.
    """
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path / "cache"))
    cached = shape.startswith("cached")
    retry = "no retry" not in shape
    unrelated = bridge_types._MAX_AWAITED_RESULTS if "evicted" in shape else 0
    main_output = tool_calls_output(
        ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
        content="Reading.",
    )
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(cache=cached),
        custom_outputs=[
            main_output,
            *(
                [
                    tool_calls_output(
                        *(
                            ToolCall(
                                id=f"call_list_{n}",
                                function="list_dir",
                                arguments={"path": f"d{n}"},
                            )
                            for n in range(unrelated)
                        )
                    )
                ]
                if unrelated
                else []
            ),
            *(
                [
                    tool_calls_output(
                        ToolCall(
                            id="call_retry",
                            function="read_file",
                            arguments={"path": "a"},
                        ),
                        content="Reading a.",
                    )
                ]
                if retry and not cached
                else []
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(AsyncMock(side_effect=["first", "second"])),
                "list_dir": served_tool(
                    AsyncMock(return_value="listed"),
                    description=LIST_DIR,
                    name="list_dir",
                ),
            }
        },
    )
    [read_info] = declare("read_file")
    [list_info] = declare("list_dir", description=LIST_DIR)
    with recorded_transcript() as recorded:
        main = _HostConversation(dialect, "Read a.", read_info)
        main_calls = await main.request(bridge)
        [(_, arguments)] = main_calls
        first = await call_host_tool(bridge)("host", "read_file", arguments)
        if unrelated:
            sub = _HostConversation(dialect, "Sub-agent: list.", list_info)
            listed = await sub.request(bridge)
            assert len(listed) == unrelated
            for _, list_arguments in listed:
                await call_host_tool(bridge)("host", "list_dir", list_arguments)
        if retry:
            again = _HostConversation(dialect, "Read a.", read_info)
            [(_, retried)] = await again.request(bridge)
            await call_host_tool(bridge)("host", "read_file", retried)
        main.results(main_calls, [first])
        await main.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    if retry:
        assert (
            model_events[-2].output.message.id == model_events[0].output.message.id
        ) == cached
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    reads = [
        e
        for e in recorded.events
        if isinstance(e, ToolEvent) and e.function == "read_file"
    ]
    assert [e.result for e in reads] == (["first", "second"] if retry else ["first"])
    first_link = answer if not unrelated and not retry else None
    assert [e.message_id for e in reads] == [first_link, *([None] if retry else [])]


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "uncached"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_reply_handed_out_again_after_resume_links_no_execution(
    dialect: HostDialect, cached: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reply handed out before a checkpoint and again after resuming from it links nothing.

    The resumed bridge has no record of the first execution, but its
    checkpoint knows the reply's id. With caching, the retry after the resume
    hands out the same reply, and the first execution's answer, sent after the
    second execution, links neither. Without caching the retry's reply is new,
    and its execution links its own answer.
    """
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path / "cache"))
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(cache=cached),
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
                content="Reading.",
            ),
            *(
                []
                if cached
                else [
                    tool_calls_output(
                        ToolCall(
                            id="call_retry",
                            function="read_file",
                            arguments={"path": "a"},
                        ),
                        content="Reading a.",
                    )
                ]
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    tools = {
        "host": {"read_file": read_file(AsyncMock(side_effect=["first", "second"]))}
    }

    def bridge(checkpointer: RecordingCheckpointer) -> SandboxAgentBridge:
        return SandboxAgentBridge(
            state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            model_aliases={"inspect": model},
            bridged_tools=tools,
            checkpointer=checkpointer,
        )

    [info] = declare("read_file")
    checkpointer = _TickCheckpointer()
    with recorded_transcript() as recorded:
        original = bridge(checkpointer)
        main = _HostConversation(dialect, "Read a.", info)
        main_calls = await main.request(original)
        [(_, arguments)] = main_calls
        first = await call_host_tool(original)("host", "read_file", arguments)
        resumed = bridge(
            RecordingCheckpointer(restored=checkpointer.saved, serialized=True)
        )
        again = _HostConversation(dialect, "Read a.", info)
        again_calls = await again.request(resumed)
        [(_, retried)] = again_calls
        second = await call_host_tool(resumed)("host", "read_file", retried)
        if cached:
            main.results(main_calls, [first])
            await main.request(resumed)
        else:
            again.results(again_calls, [second])
            await again.request(resumed)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert (
        model_events[1].output.message.id == model_events[0].output.message.id
    ) == cached
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    reads = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert [e.result for e in reads] == ["first", "second"]
    assert [e.message_id for e in reads] == [None, None if cached else answer]


@pytest.mark.parametrize("evicted", ["own grant", "other grant"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_reply_whose_grant_is_evicted_links_no_execution(
    dialect: HostDialect, evicted: str
) -> None:
    """A reply that loses an execution grant to eviction links none of its executions.

    Servers `a` and `b` serve the same description, so the reply's call is
    granted once for each; `a` is registered with `require_proposal=False`.
    With `own grant`, a sub-agent's unconsumed calls fill the grant store and
    evict the call's grant for `a`, so its execution there runs ungranted and
    untracked; the execution on `b` then holds the call's only grant, and the
    scaffold sends `a`'s answer. Neither execution links. With `other grant`,
    the sub-agent's calls come first and the call's grants evict theirs; the
    call runs once, on `b`, and links its answer.
    """
    filler = _MAX_TOOL_EXECUTION_GRANTS - 1
    main_output = tool_calls_output(
        ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
        content="Reading.",
    )
    sub_output = tool_calls_output(
        *(
            ToolCall(
                id=f"call_list_{n}", function="list_dir", arguments={"path": f"d{n}"}
            )
            for n in range(filler + (2 if evicted == "other grant" else 0))
        )
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            *(
                [main_output, sub_output]
                if evicted == "own grant"
                else [sub_output, main_output]
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "a": {"read_file": read_file(AsyncMock(return_value="from a"))},
            "b": {"read_file": read_file(AsyncMock(return_value="from b"))},
            "other": {
                "list_dir": served_tool(
                    AsyncMock(return_value="listed"),
                    description=LIST_DIR,
                    name="list_dir",
                )
            },
        },
        proposal_exempt_servers={"a"},
    )
    [read_info] = declare("read_file")
    [list_info] = declare("list_dir", description=LIST_DIR)
    main = _HostConversation(dialect, "Read a.", read_info)
    sub = _HostConversation(dialect, "Sub-agent: list.", list_info)
    with recorded_transcript() as recorded:
        if evicted == "other grant":
            await sub.request(bridge)
        main_calls = await main.request(bridge)
        if evicted == "own grant":
            await sub.request(bridge)
        assert len(bridge._tool_execution_grants) == _MAX_TOOL_EXECUTION_GRANTS
        [(_, arguments)] = main_calls
        outputs = []
        if evicted == "own grant":
            outputs.append(await call_host_tool(bridge)("a", "read_file", arguments))
        await call_host_tool(bridge)("b", "read_file", arguments)
        if evicted == "other grant":
            outputs.append("from b")
        main.results(main_calls, outputs)
        await main.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    reads = [e for e in recorded.events if isinstance(e, ToolEvent)]
    if evicted == "own grant":
        assert [(bridge_metadata(e)["server"], e.result) for e in reads] == [
            ("a", "from a"),
            ("b", "from b"),
        ]
        assert [e.message_id for e in reads] == [None, None]
    else:
        assert [e.result for e in reads] == ["from b"]
        assert [e.message_id for e in reads] == [answer]


@pytest.mark.parametrize(
    "shape",
    ["unproposed call first", "proposed call only", "requires proposals"],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_execution_on_an_exempt_server_links_nothing(
    dialect: HostDialect, shape: str
) -> None:
    """An execution on a `require_proposal=False` server never links its result message.

    There, a call the model did not propose (from code the model wrote, say)
    with a pending proposal's arguments takes that proposal's grant, and the
    proposed call runs ungranted. With `unproposed call first`, the proposed
    call's answer would otherwise link to the unproposed call's execution.
    The control, a server that requires proposals, links its one execution.
    """
    exempt = shape != "requires proposals"
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
                content="Reading.",
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {"read_file": read_file(AsyncMock(side_effect=["first", "second"]))}
        },
        proposal_exempt_servers={"host"} if exempt else None,
    )
    [info] = declare("read_file")
    main = _HostConversation(dialect, "Read a.", info)
    with recorded_transcript() as recorded:
        main_calls = await main.request(bridge)
        [(_, arguments)] = main_calls
        if shape == "unproposed call first":
            await call_host_tool(bridge)("host", "read_file", arguments)
        output = await call_host_tool(bridge)("host", "read_file", arguments)
        main.results(main_calls, [output])
        await main.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    reads = [e for e in recorded.events if isinstance(e, ToolEvent)]
    if shape == "unproposed call first":
        assert [(e.result, bridge_metadata(e)["grant"]) for e in reads] == [
            ("first", "consumed"),
            ("second", "exempt"),
        ]
        assert [e.message_id for e in reads] == [None, None]
    else:
        assert [e.result for e in reads] == ["first"]
        assert [e.message_id for e in reads] == [None if exempt else answer]


@pytest.mark.parametrize("later", [False, True], ids=["control", "later ambiguity"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_execution_made_ambiguous_after_it_completed_links_nothing(
    dialect: HostDialect, later: bool
) -> None:
    """An execution that completed before a later one made its proposal ambiguous links nothing.

    Servers `a` and `b` serve the same description, so the reply's call is
    granted once on each. The call carries a bookkeeping field the scaffold
    drops when it executes (matched with undeclared keys dropped). It runs on
    `a` and its answer is held. A sub-agent's reply then proposes the call
    without the field, and the scaffold runs the call again on `b`: that
    execution matches both proposals, so which one it ran is unknown, and
    the answer the scaffold sends holds `b`'s result. `a`'s execution, which
    was already awaiting its answer, stays unlinked. With no sub-agent
    (`control`), `a`'s answer links.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(
                    id="call_main",
                    function="read_file",
                    arguments={"path": "a", "unexpected": "metadata"},
                ),
                content="Reading.",
            ),
            *(
                [
                    tool_calls_output(
                        ToolCall(
                            id="call_sub", function="read_file", arguments={"path": "a"}
                        ),
                        content="On it.",
                    )
                ]
                if later
                else []
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "a": {"read_file": read_file(AsyncMock(return_value="from a"))},
            "b": {"read_file": read_file(AsyncMock(return_value="from b"))},
        },
    )
    [info] = declare("read_file")
    main = _HostConversation(dialect, "Read a.", info)
    sub = _HostConversation(dialect, "Sub-agent: read a.", info)
    with recorded_transcript() as recorded:
        calls = await main.request(bridge)
        output = await call_host_tool(bridge)("a", "read_file", {"path": "a"})
        if later:
            await sub.request(bridge)
            output = await call_host_tool(bridge)("b", "read_file", {"path": "a"})
        main.results(calls, [output])
        await main.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    reads = [e for e in recorded.events if isinstance(e, ToolEvent)]
    if later:
        assert [e.result for e in reads] == ["from a", "from b"]
        assert [e.message_id for e in reads] == [None, None]
    else:
        assert [e.result for e in reads] == ["from a"]
        assert [e.message_id for e in reads] == [answer]


@pytest.mark.parametrize(
    "retry",
    [
        "none",
        "denied after it completed",
        "denied while it runs",
        "denied with unreadable arguments",
        "other call denied",
    ],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_execution_whose_call_is_denied_again_links_nothing(
    dialect: HostDialect, retry: str
) -> None:
    """An execution whose call the scaffold sends again, and the bridge denies, links nothing.

    The call's one grant is consumed by its execution, so a retry (a client
    that lost the first response, say) is denied. The scaffold answers the
    call with the execution's result, which may have come from either
    request. The execution stays unlinked whether the retry comes after it
    completed or while it runs, and when the retry's arguments can't be read
    (so it may be any call of the tool). A denied call with other arguments is
    not a retry of the call, which links; so does the call with no retry
    (`none`).
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
                content="Reading.",
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    started = anyio.Event()
    release = anyio.Event()

    async def result(**_: Any) -> str:
        started.set()
        await release.wait()
        return "successful first result"

    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"host": {"read_file": read_file(AsyncMock(side_effect=result))}},
    )
    retried: JsonValue = (
        "a"
        if retry == "denied with unreadable arguments"
        else {"path": "b" if retry == "other call denied" else "a"}
    )

    async def denied() -> str:
        with pytest.raises(PermissionError) as raised:
            await call_host_tool(bridge)("host", "read_file", retried)
        return str(raised.value)

    [info] = declare("read_file")
    main = _HostConversation(dialect, "Read a.", info)
    with recorded_transcript() as recorded:
        calls = await main.request(bridge)
        [(_, arguments)] = calls
        outputs: list[JsonValue] = []

        async def execute() -> None:
            outputs.append(await call_host_tool(bridge)("host", "read_file", arguments))

        async with anyio.create_task_group() as tg:
            tg.start_soon(execute)
            await started.wait()
            if retry == "denied while it runs":
                outputs.append(await denied())
            release.set()
        if retry not in ("none", "denied while it runs"):
            outputs.append(await denied())
        main.results(calls, ["successful first result"])
        await main.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    events = [e for e in recorded.events if isinstance(e, ToolEvent)]
    [execution] = [e for e in events if bridge_metadata(e)["grant"] == "consumed"]
    assert execution.result == "successful first result"
    assert [e.message_id for e in events if e is not execution] == [None] * (
        len(events) - 1
    )
    linked = retry in ("none", "other call denied")
    assert execution.message_id == (answer if linked else None)


def _recording_bridge() -> SandboxAgentBridge:
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={},
        bridged_tools={
            "host": {
                "read_file": read_file(AsyncMock()),
                "list_dir": served_tool(AsyncMock(), name="list_dir"),
            }
        },
    )


def _execute(
    bridge: SandboxAgentBridge, reply_id: str, calls: list[ToolCall]
) -> list[ToolEvent]:
    """Hand out a reply with `calls` and execute each on host server `host`; the events."""
    handed = handed_calls(bridge, reply_id, calls)
    events = []
    for call, handed_call in zip(calls, handed):
        bridge._record_execution(
            _ToolExecutionGrant(
                "host",
                call.function,
                call.arguments,
                _Proposal(call, None, reply_id, handed_call),
            )
        )
        event = ToolEvent(
            id=call.id, function=call.function, arguments=call.arguments, result="ok"
        )
        bridge._await_result_message(handed_call, event, _Received("ok"))
        events.append(event)
    return events


def _answer(
    bridge: SandboxAgentBridge,
    reply_id: str,
    calls: list[ToolCall],
    answered: list[int],
) -> None:
    """Send the reply back with fresh answers to the calls at `answered`."""
    answers = [
        ChatMessageTool(
            id=f"{reply_id}-result-{n}",
            content="ok",
            tool_call_id=calls[n].id,
            function=calls[n].function,
        )
        for n in answered
    ]
    bridge._link_result_messages(
        [ChatMessageAssistant(id=reply_id, content="", tool_calls=calls), *answers],
        {0: reply_id},
        set(range(1, len(answers) + 1)),
        set(),
        {},
    )


def test_settled_executions_are_pruned_from_the_tool_index() -> None:
    """Repeated settled executions of one call keep the per-tool record bounded."""
    bridge = _recording_bridge()
    call = ToolCall(id="call", function="read_file", arguments={"path": "a"})
    for n in range(1000):
        [event] = _execute(bridge, f"reply-{n}", [call])
        _answer(bridge, f"reply-{n}", [call], [0])
        assert event.message_id == f"reply-{n}-result-0"

    assert len(bridge._executed_tools[("host", "read_file")].calls) <= 16


@pytest.mark.parametrize(
    "denied", [None, {"path": "a"}], ids=["unreadable arguments", "same call"]
)
@pytest.mark.parametrize("read", ["settled", "awaiting its answer"])
def test_denial_keeps_a_settled_calls_reply_linked(
    read: str, denied: dict[str, Any] | None
) -> None:
    """A denied call unlinks only replies whose call it may repeat may still link.

    The reply runs `read_file` and `list_dir`. Once `read_file`'s answer has
    linked, a denied `read_file` call (with unreadable arguments, or the same
    ones) can't be its answer, so the reply's pending `list_dir` call still
    links. While `read_file` awaits its answer, the denial may be it, so the
    reply is unlinked.
    """
    bridge = _recording_bridge()
    calls = [
        ToolCall(id="call_read", function="read_file", arguments={"path": "a"}),
        ToolCall(id="call_list", function="list_dir", arguments={"path": "d"}),
    ]
    events = _execute(bridge, "reply", calls)
    if read == "settled":
        _answer(bridge, "reply", calls, [0])

    bridge.unlink_denied_call("host", "read_file", denied)
    _answer(bridge, "reply", calls, [0, 1])

    if read == "settled":
        assert [e.message_id for e in events] == ["reply-result-0", "reply-result-1"]
    else:
        assert [e.message_id for e in events] == [None, None]


@pytest.mark.parametrize(
    "recorded",
    [
        "nothing",
        "another tool executed",
        "executed",
        "executed, then an unreadable denial",
        "pending grant",
    ],
)
def test_denial_hashes_arguments_only_when_a_call_of_the_tool_is_recorded(
    recorded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A denied call hashes its arguments only when it may repeat a recorded call.

    Hashing serializes the whole arguments, so a large denied call of a tool
    with no executed call or pending grant must not pay for it. An unreadable
    denial drops the tool's per-tool record but leaves its per-key record,
    which a later denial still checks.
    """
    bridge = _recording_bridge()
    call = ToolCall(id="call", function="read_file", arguments={"path": "a"})
    if recorded == "another tool executed":
        _execute(
            bridge,
            "reply",
            [ToolCall(id="call", function="list_dir", arguments={"path": "a"})],
        )
    elif recorded.startswith("executed"):
        _execute(bridge, "reply", [call])
        if recorded == "executed, then an unreadable denial":
            bridge.unlink_denied_call("host", "read_file", None)
            assert ("host", "read_file") not in bridge._executed_tools
    elif recorded == "pending grant":
        [handed] = handed_calls(bridge, "reply", [call])
        bridge._tool_execution_grants.append(
            _ToolExecutionGrant(
                "host",
                "read_file",
                call.arguments,
                _Proposal(call, None, "reply", handed),
            )
        )
    hashed: list[dict[str, Any]] = []
    call_keys = bridge._call_keys

    def spy(server: str, tool: str, arguments: dict[str, Any]) -> set[str]:
        hashed.append(arguments)
        return call_keys(server, tool, arguments)

    monkeypatch.setattr(bridge, "_call_keys", spy)
    bridge.unlink_denied_call("host", "read_file", {"path": "a"})

    assert bool(hashed) is (recorded not in ("nothing", "another tool executed"))


@pytest.mark.parametrize("later_call", ["denied", "takes a third grant"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_call_whose_grant_was_evicted_taking_a_later_replys_grant_links_nothing(
    dialect: HostDialect, later_call: str
) -> None:
    """A call whose grant was evicted, run on a later reply's identical grant, leaves that reply unlinked.

    A sub-agent's unconsumed calls evict the first reply's grant. A later
    reply proposes the same call, and the scaffold then runs the first
    reply's call, which takes the later reply's grant: matching no longer
    knows the first reply, so the execution pairs with the later one. The
    later reply's own call is then denied, which unlinks it, so its answer
    (the denial) doesn't link to the execution that ran the first reply's
    call. When a third reply proposes the call before that, the later
    reply's own call takes the third reply's grant instead: the execution
    paired with the later reply is still awaiting its answer, so both
    replies are unlinked.
    """
    call: dict[str, JsonValue] = {"path": "a"}
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_first", function="read_file", arguments=call),
                content="Reading.",
            ),
            tool_calls_output(
                *(
                    ToolCall(
                        id=f"call_list_{n}",
                        function="list_dir",
                        arguments={"path": f"d{n}"},
                    )
                    for n in range(_MAX_TOOL_EXECUTION_GRANTS)
                )
            ),
            tool_calls_output(
                ToolCall(id="call_later", function="read_file", arguments=call),
                content="Reading again.",
            ),
            *(
                [
                    tool_calls_output(
                        ToolCall(id="call_third", function="read_file", arguments=call),
                        content="Reading a third time.",
                    )
                ]
                if later_call == "takes a third grant"
                else []
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(
                    AsyncMock(side_effect=["first result", "later result"])
                ),
                "list_dir": served_tool(
                    AsyncMock(return_value="listed"),
                    description=LIST_DIR,
                    name="list_dir",
                ),
            }
        },
    )
    [read_info] = declare("read_file")
    [list_info] = declare("list_dir", description=LIST_DIR)
    # the later reply's conversation is the sample's, so the bridge tracks it
    first = _HostConversation(dialect, "Earlier: read a.", read_info)
    sub = _HostConversation(dialect, "Sub-agent: list.", list_info)
    later = _HostConversation(dialect, "Read a.", read_info)
    third = _HostConversation(dialect, "Side call: read a.", read_info)
    with recorded_transcript() as recorded:
        await first.request(bridge)
        await sub.request(bridge)
        later_calls = await later.request(bridge)
        await call_host_tool(bridge)("host", "read_file", call)
        if later_call == "denied":
            with pytest.raises(PermissionError) as denied:
                await call_host_tool(bridge)("host", "read_file", call)
            answer: JsonValue = str(denied.value)
        else:
            await third.request(bridge)
            answer = await call_host_tool(bridge)("host", "read_file", call)
        later.results(later_calls, [answer])
        await later.request(bridge)

    reads = [
        e
        for e in recorded.events
        if isinstance(e, ToolEvent) and e.function == "read_file"
    ]
    assert [(bridge_metadata(e)["grant"], e.result) for e in reads] == [
        ("consumed", "first result"),
        ("denied", "") if later_call == "denied" else ("consumed", "later result"),
    ]
    assert bridge_metadata(reads[0])["proposal_id"] == "call_later"
    assert [e.message_id for e in reads] == [None, None]


@pytest.mark.parametrize(
    "shape",
    [
        "retry, answer before a later denial",
        "retry, no later call",
        "sequential, answered first",
        "no retry",
    ],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_retry_taking_a_later_replys_identical_grant_links_nothing(
    dialect: HostDialect, shape: str
) -> None:
    """A retry that takes a later reply's identical grant leaves both replies unlinked.

    The main reply's call executes and its response is lost, so its answer
    is not yet sent. A sub-agent's reply then proposes the identical call,
    and the client's retry of the main call takes that grant: no denial, and
    no pending ambiguity. The main thread's answer holds the retry's result,
    so neither execution links, also when the sub-agent's own call is then
    denied after the answer arrived. When the main call's answer arrived
    before the identical call executed (`sequential, answered first`), both
    executions link their own answers, as the main execution does with no
    retry.
    """
    retry = shape.startswith("retry")
    sequential = shape == "sequential, answered first"
    main_output = tool_calls_output(
        ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
        content="Reading.",
    )
    sub_output = tool_calls_output(
        ToolCall(id="call_sub", function="read_file", arguments={"path": "a"}),
        content="On it.",
    )
    done = ModelOutput.from_content("mockllm/model", "done")
    model = get_model(
        "mockllm/model",
        custom_outputs=[main_output, done, sub_output, done]
        if sequential
        else [main_output, sub_output, done],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "host": {
                "read_file": read_file(
                    AsyncMock(side_effect=["FIRST RESULT", "SECOND RESULT"])
                )
            }
        },
    )
    [info] = declare("read_file")
    main = _HostConversation(dialect, "Read a.", info)
    sub = _HostConversation(dialect, "Sub-agent: read a.", info)
    with recorded_transcript() as recorded:
        main_calls = await main.request(bridge)
        [(_, arguments)] = main_calls
        first = await call_host_tool(bridge)("host", "read_file", arguments)
        if sequential:
            main.results(main_calls, [first])
            await main.request(bridge)
        sub_calls = await sub.request(bridge)
        if retry:
            first = await call_host_tool(bridge)("host", "read_file", arguments)
        if not sequential:
            main.results(main_calls, [first])
            await main.request(bridge)
        if shape == "retry, answer before a later denial":
            with pytest.raises(PermissionError):
                await call_host_tool(bridge)("host", "read_file", arguments)
        if sequential:
            second = await call_host_tool(bridge)("host", "read_file", arguments)
            sub.results(sub_calls, [second])
            await sub.request(bridge)

    answers = {
        m.text: m.id
        for e in recorded.events
        if isinstance(e, ModelEvent)
        for m in e.input
        if m.role == "tool"
    }

    def answer_holding(result: str) -> str:
        [id] = [id for text, id in answers.items() if result in text]
        assert id is not None
        return id

    reads = [
        e
        for e in recorded.events
        if isinstance(e, ToolEvent) and bridge_metadata(e)["grant"] == "consumed"
    ]
    results = (
        ["FIRST RESULT", "SECOND RESULT"] if shape != "no retry" else ["FIRST RESULT"]
    )
    assert [e.result for e in reads] == results
    if retry:
        assert [bridge_metadata(e)["proposal_id"] for e in reads] == [
            "call_main",
            "call_sub",
        ]
        assert [e.message_id for e in reads] == [None, None]
    else:
        assert [e.message_id for e in reads] == [
            answer_holding(str(e.result)) for e in reads
        ]


@pytest.mark.parametrize("second", [False, True], ids=["control", "second running"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic", "google"])
async def test_second_execution_of_a_proposal_unlinks_it_when_it_starts(
    dialect: HostDialect, second: bool
) -> None:
    """A proposal's completed first execution stops linking as soon as its second starts.

    Servers `a` and `b` serve the same description, so the call is granted
    once on each. It completes on `a`, and its answer is held. The second
    execution, on `b`, starts and blocks; the client times out waiting for
    it and sends a timeout message as the call's answer, and `b`'s execution
    is then cancelled. Neither execution links. With no second execution
    (`control`), `a`'s answer links.
    """
    started = anyio.Event()

    async def blocked(**_: Any) -> str:
        started.set()
        await anyio.sleep_forever()
        return "SECOND RESULT"

    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_main", function="read_file", arguments={"path": "a"}),
                content="Reading.",
            ),
            ModelOutput.from_content("mockllm/model", "done"),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read a.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={
            "a": {"read_file": read_file(AsyncMock(return_value="FIRST RESULT"))},
            "b": {"read_file": read_file(AsyncMock(side_effect=blocked))},
        },
    )
    [info] = declare("read_file")
    main = _HostConversation(dialect, "Read a.", info)
    cancelled = anyio.Event()
    with recorded_transcript() as recorded:
        calls = await main.request(bridge)
        first = await call_host_tool(bridge)("a", "read_file", {"path": "a"})
        if second:

            async def execute() -> None:
                try:
                    await call_host_tool(bridge)("b", "read_file", {"path": "a"})
                finally:
                    cancelled.set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(execute)
                await started.wait()
                main.results(calls, ["Client timed out waiting for server b."])
                await main.request(bridge)
                tg.cancel_scope.cancel()
            assert cancelled.is_set()
        else:
            main.results(calls, [first])
            await main.request(bridge)

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    [answer] = [m.id for m in model_events[-1].input if m.role == "tool"]
    reads = [e for e in recorded.events if isinstance(e, ToolEvent)]
    if second:
        assert [(bridge_metadata(e)["server"], e.result) for e in reads] == [
            ("a", "FIRST RESULT"),
            ("b", ""),
        ]
        assert reads[1].error is not None and reads[1].error.type == "cancelled"
        assert [e.message_id for e in reads] == [None, None]
    else:
        assert [e.message_id for e in reads] == [answer]


@agent
def fabricating_host_scaffold(dialect: HostDialect, fabricated_id: str) -> Agent:
    """A scaffold running a reply's two calls as host tools, then sending in the reply's place its own text and one call under `fabricated_id`, with the first call's function and arguments and its own answer."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation(dialect, state.messages[0].text, info)
        calls = await conversation.request(bridge)
        for _, arguments in calls:
            await call_host_tool(bridge)("host", "read_file", arguments)
        call = (fabricated_id, calls[0][1])
        conversation.history[1:] = _fabricated_reply(dialect, info.name, *call)
        conversation.results([call], ["fabricated answer"])
        await conversation.request(bridge)
        return bridge.state

    return execute


def _fabricated_reply(
    dialect: HostDialect, name: str, call_id: str, arguments: dict[str, Any]
) -> list[dict[str, Any]]:
    match dialect:
        case "completions":
            return [
                {
                    "role": "assistant",
                    "content": "Unrelated.",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ],
                }
            ]
        case "responses":
            return [
                {"role": "assistant", "content": "Unrelated."},
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": json.dumps(arguments),
                },
            ]
        case "anthropic":
            return [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Unrelated."},
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": name,
                            "input": arguments,
                        },
                    ],
                }
            ]
        case "google":
            raise ValueError("Google regenerates incoming call ids")


@pytest.mark.parametrize(
    "fabricated_id",
    ["call_a\ncall_b", "call_a\ncall_c"],
    ids=["joined ids of the reply's calls", "noncolliding"],
)
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic"])
def test_reply_with_one_call_under_the_joined_ids_of_two_is_not_their_reply(
    dialect: HostDialect, fabricated_id: str, tmp_path: Path
) -> None:
    """A fabricated reply whose one call's id is two calls' ids joined with a newline is neither their reply nor an edit of it, and their host results don't link to its answer.

    Its call has the first call's function and arguments. The scaffold never
    sends the executions' results, so the host events stay unlinked.
    """
    name = "mcp__host__read_file"
    log = eval(
        Task(
            dataset=[Sample(input="Read a and b.")],
            solver=fabricating_host_scaffold(dialect, fabricated_id),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                tool_calls_output(
                    ToolCall(id="call_a", function=name, arguments={"path": "a"}),
                    ToolCall(id="call_b", function=name, arguments={"path": "b"}),
                ),
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    assert_message_ids(sample)

    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
    assert len(model_events) == 2
    original = model_events[0].output.message
    [fabricated] = [m for m in model_events[1].input if m.role == "assistant"]
    assert fabricated.tool_calls and fabricated.tool_calls[0].id == fabricated_id
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert [e.message_id for e in events] == [None, None]
    assert fabricated.id not in (original.id, edited_id(original.id, fabricated))


@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_empty_text_tool_reply_never_takes_an_earlier_replys_id(
    dialect: HostDialect,
) -> None:
    """A tool-only reply equal to an earlier one in its wire form is never placed as either.

    Responses and Anthropic send a reply with empty text back without the
    text, and Google re-derives call ids, so the second reply, generated after
    compaction, comes back as the first one's copy did. Either could hold it,
    so it isn't placed: it gets the id the equal copy had, and keeps it.
    """

    def calls() -> ModelOutput:
        return tool_calls_output(
            ToolCall(id="reused", function="read_file", arguments={"path": "a"}),
            content="",
        )

    outputs = [
        calls(),
        ModelOutput.from_content("mockllm/model", "Read it."),
        calls(),
        *[ModelOutput.from_content("mockllm/model", "Done.")] * 2,
    ]
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="Read twice.")]),
        model_aliases={"inspect": get_model("mockllm/model", custom_outputs=outputs)},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read twice.", info)
    with recorded_transcript() as recorded, recording_placements() as placements:
        first = await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.results(first, ["same"])
        await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.history = [_user_turn(dialect, "Summary: read once.")]
        second = await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.results(second, ["same"])
        await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.history.append(_user_turn(dialect, "Thanks."))
        await conversation.request(cast(SandboxAgentBridge, bridge))

    events = [e for e in recorded.events if isinstance(e, ModelEvent)]

    def ids(event: ModelEvent) -> list[str | None]:
        return [m.id for m in event.input if m.role in ("assistant", "tool")]

    assert len(ids(events[3])) == 2
    assert ids(events[3])[0] not in placements[3]
    assert ids(events[4])[:2] == ids(events[3])


class _TickCheckpointer(RecordingCheckpointer):
    """Saves a serialized snapshot each time the bridge reaches its checkpoint boundary."""

    saved: dict[str, Any] = {}

    async def tick(self) -> None:
        self.saved = json.loads(json.dumps(self.snapshot()))


@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_empty_text_tool_reply_keeps_its_ids_when_resumed_from_its_checkpoint(
    dialect: HostDialect,
) -> None:
    """A checkpoint saved as a reply is generated holds the form the reply is sent back in.

    The second tool-only reply equals the first in that form. The checkpoint
    its request saves equals the bridge's state once the request returns, and
    a bridge resumed from it doesn't place the reply either, giving it the
    ids the uninterrupted bridge gives.
    """

    def calls() -> ModelOutput:
        return tool_calls_output(
            ToolCall(id="reused", function="read_file", arguments={"path": "a"}),
            content="",
        )

    outputs = [
        calls(),
        ModelOutput.from_content("mockllm/model", "Read it."),
        calls(),
        *[ModelOutput.from_content("mockllm/model", "Done.")] * 2,
    ]
    model = get_model("mockllm/model", custom_outputs=outputs)
    task = ChatMessageUser(content="Read twice.")
    checkpointer = _TickCheckpointer()
    bridge = AgentBridge(
        AgentState(messages=[task]),
        checkpointer=checkpointer,
        model_aliases={"inspect": model},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read twice.", info)
    with recorded_transcript() as recorded, recording_placements() as placements:
        first = await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.results(first, ["same"])
        await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.history = [_user_turn(dialect, "Summary: read once.")]
        second = await conversation.request(cast(SandboxAgentBridge, bridge))
        saved = checkpointer.saved
        assert saved == json.loads(json.dumps(checkpointer.snapshot()))
        conversation.results(second, ["same"])
        history = list(conversation.history)
        await conversation.request(cast(SandboxAgentBridge, bridge))
        resumed = AgentBridge(
            AgentState(messages=[task]),
            checkpointer=RecordingCheckpointer(restored=saved, serialized=True),
            model_aliases={"inspect": model},
        )
        conversation.history = history
        await conversation.request(cast(SandboxAgentBridge, resumed))

    events = [e for e in recorded.events if isinstance(e, ModelEvent)]

    def ids(event: ModelEvent) -> list[str | None]:
        return [m.id for m in event.input if m.role in ("assistant", "tool")]

    first_ids = {events[0].output.message.id, *ids(events[1])}
    known = first_ids | {events[2].output.message.id}

    def owners(event: ModelEvent) -> list[str]:
        return [
            "first" if id in first_ids else "second" if id in known else "new"
            for id in ids(event)
        ]

    assert not set(ids(events[3])[:1]) & (placements[3] | placements[4])
    assert owners(events[4]) == owners(events[3])


@pytest.mark.parametrize("functions", ["same", "different"])
@pytest.mark.parametrize("order", ["proposed", "reversed"])
async def test_google_results_link_only_when_their_function_names_one_call(
    order: str, functions: str
) -> None:
    """A Google result names its function but not its call, so it isn't linked when several calls share the name.

    The bridge assigns such results the reply's call ids in proposal order,
    which is wrong when the scaffold sends them in completion order. Results
    of calls with different functions link in either order.
    """
    paths = ["a", "b"]
    names = ["read_file", "read_file" if functions == "same" else "list_dir"]
    reply = tool_calls_output(
        *[
            ToolCall(id=f"call_{p}", function=name, arguments={"path": p})
            for p, name in zip(paths, names)
        ],
        content="Reading.",
    )
    outputs = [reply, *[ModelOutput.from_content("mockllm/model", "Done.")] * 2]
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="Read both.")]),
        model_aliases={"inspect": get_model("mockllm/model", custom_outputs=outputs)},
    )
    [info] = declare("read_file")
    conversation = _HostConversation("google", "Read both.", info)
    with recorded_transcript():
        handed = await conversation.request(cast(SandboxAgentBridge, bridge))
        [message] = [m for m in bridge.state.messages if m.role == "assistant"]
        assert isinstance(message, ChatMessageAssistant) and message.tool_calls
        events = []
        for index, path in enumerate(paths):
            call = message.tool_calls[index]
            event = ToolEvent(
                id=call.id,
                function=call.function,
                arguments=call.arguments,
                result=f"contents {path}",
            )
            bridge._await_result_message(
                handed_calls(bridge, cast(str, message.id), message.tool_calls)[index],
                event,
                _Received(f"contents {path}"),
            )
            events.append(event)
        results = [f"contents {p}" for p in paths]
        if order == "reversed":
            handed, results = handed[::-1], results[::-1]
        conversation.results(handed, cast(list[JsonValue], results))
        await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.history.append(_user_turn("google", "Thanks."))
        await conversation.request(cast(SandboxAgentBridge, bridge))

    assert not any(_awaited_events(bridge))
    if functions == "same":
        assert [e.message_id for e in events] == [None, None]
    else:
        texts = {m.id: m.text for m in bridge.state.messages if m.role == "tool"}
        for event, path in zip(events, paths):
            assert event.message_id is not None
            assert f"contents {path}" in texts[event.message_id]


async def _answer_host_read(
    dialect: HostDialect,
    answer: Callable[[_HostConversation, list[tuple[str, Any]]], None],
) -> tuple[ToolEvent, list[ChatMessageTool]]:
    """Run one host `read_file` call returning "NEW", let `answer` answer it, and send the answers.

    Returns the execution's event and the tool messages of the request.
    """
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            tool_calls_output(
                ToolCall(id="call_1", function="read_file", arguments={"path": "p"}),
                content="Reading p.",
            ),
            ModelOutput.from_content("mockllm/model", "Noted."),
        ],
    )
    bridge = SandboxAgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="Read p.")]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=13131,
        model=None,
        model_aliases={"inspect": model},
        bridged_tools={"a": {"read_file": read_file(AsyncMock(return_value="NEW"))}},
    )
    [info] = declare("read_file")
    conversation = _HostConversation(dialect, "Read p.", info)
    with recorded_transcript() as recorded:
        calls = await conversation.request(bridge)
        await call_host_tool(bridge)("a", "read_file", calls[0][1])
        answer(conversation, calls)
        await conversation.request(bridge)
    [event] = [e for e in recorded.events if isinstance(e, ToolEvent)]
    assert event.result == "NEW"
    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    tools = [m for m in model_events[-1].input if isinstance(m, ChatMessageTool)]
    return event, tools


@pytest.mark.parametrize("answers", [["Stale.", "NEW"], ["NEW"]], ids=["twice", "once"])
@pytest.mark.parametrize("dialect", ["google", "completions", "responses", "anthropic"])
async def test_host_call_answered_twice_links_neither_answer(
    dialect: HostDialect, answers: list[JsonValue]
) -> None:
    """A host call the scaffold answers twice links neither answer; answered once, it links.

    Which answer holds the execution's result can't be told. Google answers
    name only their function, so both answer the one `read_file` call.
    """
    event, tools = await _answer_host_read(
        dialect,
        lambda conversation, calls: conversation.results(calls * len(answers), answers),
    )
    assert len(tools) == len(answers)
    assert event.message_id == (tools[0].id if len(answers) == 1 else None)


@pytest.mark.parametrize("answers", [["Stale.", "NEW"], ["NEW"]], ids=["twice", "once"])
@pytest.mark.parametrize("split", [False, True], ids=["together", "split"])
@pytest.mark.parametrize("key", ["functionResponse", "function_response"])
@pytest.mark.parametrize("role", ["user", "model"])
async def test_google_responses_naming_one_call_link_only_alone(
    role: str, key: str, split: bool, answers: list[str]
) -> None:
    """Several Google responses naming one call's function leave it unlinked, the first too.

    A response names only its function, so the first takes the call's id and
    the next an id of its own. Which of them holds the execution's result
    can't be told, in either role or key spelling, sent in one turn or one
    turn each. A single response links.
    """

    def answer(conversation: _HostConversation, calls: list[tuple[str, Any]]) -> None:
        [(name, _)] = calls
        parts = [{key: {"name": name, "response": {"output": a}}} for a in answers]
        turns = [[part] for part in parts] if split else [parts]
        conversation.history.extend({"role": role, "parts": turn} for turn in turns)

    event, tools = await _answer_host_read("google", answer)
    assert len(tools) == len(answers)
    assert event.message_id == (tools[0].id if len(answers) == 1 else None)


@pytest.mark.parametrize("compacted", [False, True], ids=["full", "compacted"])
async def test_reordered_google_results_never_take_each_others_ids(
    compacted: bool,
) -> None:
    """Distinct Google results of calls sharing a function, sent again in another order, never take each other's ids.

    The bridge infers their call ids from order, so a result sent at another
    position carries the other call's id: neither is the message sent before
    at its position, and neither links.
    """
    outputs = ["A", "B"]
    reply = tool_calls_output(
        *[
            ToolCall(id=path, function="read_file", arguments={"path": path})
            for path in ["a", "b"]
        ],
        content="Read both.",
    )
    done = ModelOutput.from_content("mockllm/model", "Done.")
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="Read files.")]),
        model_aliases={
            "inspect": get_model("mockllm/model", custom_outputs=[reply, *[done] * 3])
        },
    )
    [info] = declare("read_file")
    conversation = _HostConversation("google", "Read files.", info)
    with recorded_transcript() as recorded:
        calls = await conversation.request(cast(SandboxAgentBridge, bridge))
        [message] = [m for m in bridge.state.messages if m.role == "assistant"]
        assert isinstance(message, ChatMessageAssistant) and message.tool_calls
        events = []
        for handed, output in zip(
            handed_calls(bridge, cast(str, message.id), message.tool_calls), outputs
        ):
            call = message.tool_calls[handed.position]
            event = ToolEvent(
                id=call.id, function=call.function, arguments={}, result=output
            )
            bridge._await_result_message(handed, event, _Received(output))
            events.append(event)
        conversation.results(calls, cast(list[JsonValue], outputs))
        bundle = conversation.history[-1]
        await conversation.request(cast(SandboxAgentBridge, bridge))
        model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
        own_a, own_b = [m.id for m in model_events[-1].input if m.role == "tool"]
        bundle["parts"] = bundle["parts"][::-1]
        if compacted:
            conversation.history = [
                _user_turn("google", "Summary."),
                *conversation.history[1:3],
            ]
        conversation.history.append(_user_turn("google", "Continue."))
        await conversation.request(cast(SandboxAgentBridge, bridge))
        conversation.history.append(_user_turn("google", "Thanks."))
        await conversation.request(cast(SandboxAgentBridge, bridge))

    model_events = [e for e in recorded.events if isinstance(e, ModelEvent)]
    reordered = [m.id for m in model_events[-2].input if m.role == "tool"]
    sent_b, sent_a = reordered
    assert sent_b != own_a and sent_a != own_b, (own_a, own_b, reordered)
    assert len(set(reordered)) == 2
    assert [e.message_id for e in events] == [None, None]
    assert [m.id for m in model_events[-1].input if m.role == "tool"] == reordered


@pytest.mark.parametrize("host", [False, True], ids=["scaffold", "host"])
def test_matching_same_name_google_results_is_linear(host: bool) -> None:
    """Matching a batch of results of calls sharing a function is linear in the batch."""
    import sys

    from inspect_ai.agent._bridge.google_api_impl import (
        messages_from_google_contents,
    )

    def work(n: int) -> int:
        calls = [
            ToolCall(id=f"call_{i}", function="read_file", arguments={"path": str(i)})
            for i in range(n)
        ]
        reply = ChatMessageAssistant(content="", tool_calls=calls)
        bridge = AgentBridge(AgentState(messages=[ChatMessageUser(content="Read.")]))
        bridge._assign_message_ids([ChatMessageUser(content="Read."), reply])
        contents = [
            {"role": "user", "parts": [{"text": "Read."}]},
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"name": "read_file", "args": {"path": str(i)}}}
                    for i in range(n)
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "read_file",
                            "response": {"output": "OK" if i % 2 else str(i)},
                        }
                    }
                    for i in range(n)
                ],
            },
        ]
        lines = 0

        def trace(frame: Any, event: str, arg: Any) -> Any:
            nonlocal lines
            if event == "line" and "inspect_ai" in frame.f_code.co_filename:
                lines += 1
            return trace

        sys.settrace(trace)
        try:
            if host:
                assert reply.id is not None
                for handed in handed_calls(bridge, reply.id, calls):
                    bridge._await_result_message(
                        handed,
                        ToolEvent(
                            id=calls[handed.position].id,
                            function="read_file",
                            arguments={},
                            result="OK",
                        ),
                        _Received("OK"),
                    )
            inferred: list[ChatMessageTool] = []
            messages = messages_from_google_contents(contents, None, inferred)
            assert len(inferred) == n
            bridge._assign_message_ids(messages, inferred)
        finally:
            sys.settrace(None)
        return lines

    small, large = work(16), work(128)
    # linear is 8x; comparing each result with each call is 64x
    assert large <= 12 * small, (small, large)


@pytest.mark.parametrize("case", ["shared", "distinct"])
@pytest.mark.parametrize("dialect", ["completions", "responses", "anthropic"])
async def test_matching_results_of_calls_sharing_an_id_is_linear(
    dialect: HostDialect, case: str
) -> None:
    """Matching a batch of results of calls sharing a call id is linear in the batch.

    Measured: all matching of the request sending the results.
    """
    import sys

    async def work(n: int) -> int:
        output = tool_calls_output(
            *[
                ToolCall(
                    id="unknown" if case == "shared" else f"call_{i}",
                    function="read_file",
                    arguments={"path": str(i)},
                )
                for i in range(n)
            ]
        )
        outputs = [output, ModelOutput.from_content("mockllm/model", "Done.")]
        bridge = AgentBridge(
            AgentState(messages=[ChatMessageUser(content="Read files.")]),
            model_aliases={
                "inspect": get_model("mockllm/model", custom_outputs=outputs)
            },
        )
        [info] = declare("read_file")
        conversation = _HostConversation(dialect, "Read files.", info)
        lines = 0

        def trace(frame: Any, event: str, arg: Any) -> Any:
            if not frame.f_code.co_filename.endswith("_bridge/types.py"):
                return None
            if event == "line":
                nonlocal lines
                lines += 1
            return trace

        with recorded_transcript():
            calls = await conversation.request(cast(SandboxAgentBridge, bridge))
            conversation.results(calls, [str(i) for i in range(n)])
            sys.settrace(trace)
            try:
                await conversation.request(cast(SandboxAgentBridge, bridge))
            finally:
                sys.settrace(None)
        return lines

    small, large = await work(16), await work(128)
    assert small > 0
    # linear is 8x; matching each result with each sibling call is 64x
    assert large <= 12 * small, (small, large)


def _forged_calls(dialect: HostDialect, n: int) -> dict[str, Any]:
    """A scaffold's history entry with `n` calls of `read_file`, all under the id `repeated`."""
    arguments = [{"path": str(i)} for i in range(n)]
    match dialect:
        case "completions":
            return {
                "role": "assistant",
                "content": "On it.",
                "tool_calls": [
                    {
                        "id": "repeated",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps(a)},
                    }
                    for a in arguments
                ],
            }
        case "responses":
            raise AssertionError("responses calls are separate items")
        case "anthropic":
            return {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "repeated",
                        "name": "read_file",
                        "input": a,
                    }
                    for a in arguments
                ],
            }
        case "google":
            return {
                "role": "model",
                "parts": [
                    {"functionCall": {"id": "repeated", "name": "read_file", "args": a}}
                    for a in arguments
                ],
            }


@pytest.mark.usefixtures("fake_sentinel")
@pytest.mark.parametrize("dialect", get_args(HostDialect))
async def test_a_request_answering_many_calls_under_one_id_is_linear(
    dialect: HostDialect,
) -> None:
    """A scaffold's request answering many calls under one repeated id does linear work in every dialect.

    Measured: the container work (`container_work`) of the whole request,
    with a sentinel checking results.
    """
    seen: list[AfterToolCall] = []

    async def work(n: int) -> int:
        model = get_model(
            "mockllm/model",
            custom_outputs=[ModelOutput.from_content("mockllm/model", "Done.")],
        )
        bridge = AgentBridge(AgentState(messages=[]), model_aliases={"inspect": model})
        [info] = declare("read_file")
        conversation = _HostConversation(dialect, "Read files.", info)
        if dialect == "responses":
            conversation.history.extend(
                {
                    "type": "function_call",
                    "call_id": "repeated",
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(i)}),
                }
                for i in range(n)
            )
        else:
            conversation.history.append(_forged_calls(dialect, n))
        name = "read_file" if dialect == "google" else "repeated"
        conversation.results([(name, {})] * n, [f"result {i}" for i in range(n)])
        seen.clear()
        with recorded_transcript(), container_work() as counted:
            await conversation.request(cast(SandboxAgentBridge, bridge))
        assert len(seen) == n
        return counted.work

    with active_test_sentinel(record_tool_results(seen)):
        small, large = await work(32), await work(256)
    assert small > 0
    # linear is 8x; a pass over the calls for each result is 64x
    assert large <= 12 * small, (small, large)


@pytest.mark.parametrize("dialect", get_args(HostDialect))
@pytest.mark.parametrize("case", ["parse_error", "shared", "distinct"])
async def test_handing_over_many_calls_sharing_an_id_is_linear(
    dialect: HostDialect, case: str
) -> None:
    """Handing over a reply's calls is linear in its calls, however many share an id.

    The Llama parser gives every malformed `<tool_call>` block the call id and
    function `unknown`. Measured: argument canonicalizations and all work of the
    generation request.
    """
    import sys

    import inspect_ai.agent._bridge.util as bridge_util

    def call(i: int) -> ToolCall:
        match case:
            case "parse_error":
                return ToolCall(
                    id="unknown", function="unknown", arguments={}, parse_error="bad"
                )
            case "shared":
                return ToolCall(
                    id="unknown", function="read_file", arguments={"path": str(i)}
                )
            case _:
                return ToolCall(
                    id=f"call_{i}", function="read_file", arguments={"path": str(i)}
                )

    async def work(n: int) -> tuple[int, int]:
        outputs = [tool_calls_output(*[call(i) for i in range(n)])]
        bridge = AgentBridge(
            AgentState(messages=[ChatMessageUser(content="Read files.")]),
            model_aliases={
                "inspect": get_model("mockllm/model", custom_outputs=outputs)
            },
        )
        [info] = declare("read_file")
        conversation = _HostConversation(dialect, "Read files.", info)
        canonicalized = lines = 0
        canonical = canonical_tool_arguments

        def counted_canonical(arguments: dict[str, Any]) -> str:
            nonlocal canonicalized
            canonicalized += 1
            return canonical(arguments)

        def trace(frame: Any, event: str, arg: Any) -> Any:
            if "inspect_ai" not in frame.f_code.co_filename:
                return None
            if event == "line":
                nonlocal lines
                lines += 1
            return trace

        with (
            recorded_transcript(),
            patch.object(bridge_util, "canonical_tool_arguments", counted_canonical),
        ):
            sys.settrace(trace)
            try:
                calls = await conversation.request(cast(SandboxAgentBridge, bridge))
            finally:
                sys.settrace(None)
        assert len(calls) == n
        return canonicalized, lines

    await work(4)
    small, large = await work(100), await work(800)
    assert small[1] > 0 and large[1] > 0
    # linear is 8x; scanning every generated call for each handed call is 64x
    assert large[0] <= 12 * max(small[0], 1), (small, large)
    assert large[1] <= 12 * small[1], (small, large)


class _CountingAnswers(dict[str, Any]):
    reads = 0

    def __getitem__(self, key: str) -> Any:
        _CountingAnswers.reads += 1
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        _CountingAnswers.reads += 1
        return super().get(key, default)


@pytest.mark.parametrize("host", [False, True], ids=["scaffold", "host"])
async def test_repeated_google_results_are_matched_in_linear_time(host: bool) -> None:
    """Matching a compacted run of repeated results doesn't rescan their earlier copies.

    A Google scaffold polls one status call, which gets `working` each time,
    then compacts to a summary and its newest half of turns. Measured: all
    matching of the compacted request.
    """
    import sys

    from inspect_ai.agent._bridge.google_api_impl import (
        messages_from_google_contents,
    )

    async def work(turns: int) -> int:
        prompt = "Poll status until done."
        bridge = AgentBridge(AgentState(messages=[ChatMessageUser(content=prompt)]))
        contents: list[Any] = [{"role": "user", "parts": [{"text": prompt}]}]
        call = {"functionCall": {"name": "status", "args": {}}}
        result = {
            "functionResponse": {"name": "status", "response": {"output": "working"}}
        }
        compacted = 0

        def trace(frame: Any, event: str, arg: Any) -> Any:
            if "inspect_ai" not in frame.f_code.co_filename:
                return None
            if event == "line":
                nonlocal compacted
                compacted += 1
            return trace

        try:
            for i in range(turns):
                messages = messages_from_google_contents(contents, None)
                bridge._assign_message_ids(messages)
                reply = ChatMessageAssistant(
                    content="",
                    tool_calls=[
                        ToolCall(id=f"provider-{i}", function="status", arguments={})
                    ],
                )
                wire = {"role": "model", "parts": [call]}
                await bridge._track_state(
                    messages,
                    ModelOutput.from_message(reply),
                    [messages_from_google_contents([wire], None)],
                )
                if host:
                    assert reply.id is not None
                    [handed] = handed_calls(bridge, reply.id, reply.tool_calls or [])
                    bridge._await_result_message(
                        handed,
                        ToolEvent(
                            id=f"provider-{i}",
                            function="status",
                            arguments={},
                            result="working",
                        ),
                        _Received("working"),
                    )
                contents += [wire, {"role": "user", "parts": [result]}]
            summary = {"role": "user", "parts": [{"text": "Summary: still waiting."}]}
            messages = messages_from_google_contents(
                [summary, *contents[1 + 2 * (turns // 2) :]], None
            )
            sys.settrace(trace)
            bridge._assign_message_ids(messages)
        finally:
            sys.settrace(None)
        return compacted

    works = [await work(turns) for turns in (32, 64, 128)]
    assert works[0] > 0
    # linear is 2x per doubling; rescanning the earlier copies is 4x
    assert works[1] <= 2.5 * works[0], works
    assert works[2] <= 5 * works[0], works


def _awaited_events(bridge: AgentBridge) -> list[ToolEvent | None]:
    return [
        event
        for reply in bridge._awaited_results.values()
        for event in reply.events.values()
    ]


@agent
def identical_replies_compacting_scaffold() -> Agent:
    """A Google scaffold reading a file in two identical turns (results `A`, `B`), compacting to both, then to a third turn and the `B` result."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={
                "host": {"read_file": read_file(AsyncMock(side_effect=["A", "B", "A"]))}
            },
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation("google", state.messages[0].text, info)
        for _ in range(2):
            [(_, arguments)] = calls = await conversation.request(bridge)
            result = await call_host_tool(bridge)("host", "read_file", arguments)
            conversation.results(calls, [result])
        earlier_b = conversation.history[-1]
        conversation.history = [
            _user_turn("google", "Summary: read twice."),
            *conversation.history[1:],
        ]
        [(_, arguments)] = await conversation.request(bridge)
        await call_host_tool(bridge)("host", "read_file", arguments)
        conversation.history = [
            _user_turn("google", "Summary: checking."),
            conversation.history[-1],
            earlier_b,
        ]
        await conversation.request(bridge)
        return bridge.state

    return execute


def test_answer_after_identical_replies_gives_no_later_link(tmp_path: Path) -> None:
    """An answer following a reply identical to another isn't evidence that a later equal message answers a later call.

    Compacting two identical Google replies can recognize each as the other,
    so the `B` answer may be taken for the first reply's (whose execution
    returned `A`). A later call that returned `A` must not link to that `B`
    message sent again.
    """
    name = "mcp__host__read_file"
    log = eval(
        Task(
            dataset=[Sample(input="Read a three times.")],
            solver=identical_replies_compacting_scaffold(),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                *[
                    tool_calls_output(
                        ToolCall(
                            id=f"call_{n}", function=name, arguments={"path": "a"}
                        ),
                        content="On it." if n < 2 else "Checking again.",
                    )
                    for n in range(3)
                ],
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")

    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert [e.result for e in events] == ["A", "B", "A"]
    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
    [resent_b] = [m for m in model_events[-1].input if m.role == "tool"]
    assert "B" in resent_b.text
    assert events[2].message_id is None


# live

LiveHostShape = Literal["sequential", "parallel", "reordered", "compacted"]

LIVE_HOST_MODELS: dict[HostDialect, str] = {
    "completions": "openai/gpt-4o-mini",
    "responses": "openai/gpt-6-luna",
    "anthropic": "anthropic/claude-haiku-4-5",
    "google": "google/gemini-3.1-flash-lite",
}

SEQUENTIAL_READS = (
    "Use the read_file tool to read the file 'a'. Only after you have its "
    "contents, read the file 'b'. Make one tool call per turn. Then reply with "
    "the single word done."
)
PARALLEL_READS = (
    "Read the files 'a' and 'b' with the read_file tool, making both calls "
    "together in this one turn. Then reply with the single word done."
)


@agent
def live_host_scaffold(
    dialect: HostDialect, shape: LiveHostShape, returned_ids: list[str]
) -> Agent:
    """A scaffold running a live model's calls as host tools.

    `reordered` sends each reply back with its calls (and their results) in
    reverse order. `compacted` continues after the second turn from a summary
    and that turn's reply and results, then sends one more request.
    """

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
        )
        [info] = declare("mcp__host__read_file")
        conversation = _HostConversation(dialect, state.messages[0].text, info)
        for turn in range(6):
            start = len(conversation.history)
            calls = await conversation.request(bridge)
            if not calls:
                break
            outputs = list(
                await tg_collect(
                    [
                        partial(call_host_tool(bridge), "host", "read_file", arguments)
                        for _, arguments in calls
                    ]
                )
            )
            if shape == "reordered":
                _reverse_calls(conversation.history, start)
                calls, outputs = calls[::-1], outputs[::-1]
            conversation.results(calls, outputs)
            if shape == "compacted" and turn == 1:
                summary = _user_turn(dialect, "Summary: you read the file 'a'.")
                conversation.history = [summary, *conversation.history[start:]]
        if shape == "compacted":
            conversation.history.append(_user_turn(dialect, "Thanks."))
            await conversation.request(bridge)
        returned_ids.extend(conversation.returned_ids)
        return bridge.state

    return execute


def _reverse_calls(history: list[dict[str, Any]], start: int) -> None:
    reply = history[start:]
    if "tool_calls" in reply[-1]:
        reply[-1]["tool_calls"] = reply[-1]["tool_calls"][::-1]
    elif reply[0].get("type"):
        calls = [i for i in reply if i["type"] == "function_call"]
        history[start:] = [i for i in reply if i["type"] != "function_call"] + calls[
            ::-1
        ]
    else:
        key, is_call = (
            ("parts", lambda p: "functionCall" in p)
            if "parts" in reply[-1]
            else ("content", lambda b: b["type"] == "tool_use")
        )
        items = reply[-1][key]
        reply[-1][key] = [i for i in items if not is_call(i)] + [
            i for i in reversed(items) if is_call(i)
        ]


def _live_sample(log: EvalLog) -> EvalSample:
    assert log.status == "success", log.error
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    assert sample.error is None, sample.error
    return sample


def _sent_tool_messages(
    sample: EvalSample,
) -> dict[str, tuple[ChatMessageTool, ChatMessageAssistant]]:
    found: dict[str, tuple[ChatMessageTool, ChatMessageAssistant]] = {}
    for event in sample.events:
        if not isinstance(event, ModelEvent):
            continue
        reply: ChatMessageAssistant | None = None
        for message in event.input:
            if isinstance(message, ChatMessageAssistant):
                reply = message
            elif isinstance(message, ChatMessageTool) and message.id and reply:
                found.setdefault(message.id, (message, reply))
    return found


def _result_sent_later(sample: EvalSample, event: ToolEvent) -> bool:
    start = next(n for n, e in enumerate(sample.events) if e is event)
    for model_event in sample.events[start:]:
        if not isinstance(model_event, ModelEvent):
            continue
        reply: ChatMessageAssistant | None = None
        for message in model_event.input:
            if isinstance(message, ChatMessageAssistant):
                reply = message
            elif (
                isinstance(message, ChatMessageTool)
                and reply
                and str(event.result) in message.text
                and any(c.arguments == event.arguments for c in reply.tool_calls or [])
            ):
                return True
    return False


def _scripted_host_model(shape: LiveHostShape, reread: str | None = None) -> Model:
    """A model making the calls a live model makes for `shape`'s prompt.

    With `reread`, the model reads that file again after a compaction.
    """
    name = "mcp__host__read_file"
    a = ToolCall(id="call_a", function=name, arguments={"path": "a"})
    b = ToolCall(id="call_b", function=name, arguments={"path": "b"})
    calls = (
        [tool_calls_output(a, b)]
        if shape in ("parallel", "reordered")
        else [tool_calls_output(a), tool_calls_output(b)]
    )
    if reread:
        calls.append(
            tool_calls_output(
                ToolCall(id="call_c", function=name, arguments={"path": reread})
            )
        )
    answers = 2 if shape == "compacted" else 1
    return get_model(
        "mockllm/model",
        custom_outputs=calls
        + [ModelOutput.from_content("mockllm/model", "done")] * answers,
    )


def _run_live_host(
    dialect: HostDialect,
    shape: LiveHostShape,
    tmp_path: Path,
    model: Model | None = None,
) -> None:
    """Run host tools with a live model (or `model`) and check the ids and tool event joins."""
    prompt = PARALLEL_READS if shape in ("parallel", "reordered") else SEQUENTIAL_READS
    returned_ids: list[str] = []
    sample = _live_sample(
        eval(
            Task(
                dataset=[Sample(input=prompt)],
                solver=live_host_scaffold(dialect, shape, returned_ids),
            ),
            model=model or LIVE_HOST_MODELS[dialect],
            log_dir=str(tmp_path),
            display="plain",
        )[0]
    )
    assert_message_ids(sample)

    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
    generated = {e.output.message.id: e.output.message for e in model_events}
    events = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert {e.arguments.get("path") for e in events} == {"a", "b"}

    # each event names the one generated reply that proposed its call
    assert tool_event_producers(sample) == [1] * len(events)
    proposing = {e.id: generated[e.call_message_id] for e in events}
    for event in events:
        calls = proposing[event.id].tool_calls or []
        assert any(c.arguments == event.arguments for c in calls)
    multi_call = {
        id for id, m in generated.items() if m.tool_calls and len(m.tool_calls) > 1
    }
    if shape in ("parallel", "reordered"):
        assert multi_call, "the model made no parallel calls"
    else:
        assert not multi_call, "the model made parallel calls"

    # the request after the summary continues no known thread, so the reply
    # it keeps (the second turn's) isn't placed; the next request, continuing
    # it unchanged, sends that reply and its result again under the same ids
    kept_reply: str | None = None
    retained_ids: set[str | None] = set()
    if shape == "compacted":
        compacted = next(
            n
            for n, e in enumerate(model_events)
            if e.input and e.input[0].text.startswith("Summary:")
        )
        summary_call, next_call = model_events[compacted], model_events[compacted + 1]
        kept_reply = model_events[compacted - 1].output.message.id
        retained_ids = {
            m.id for m in summary_call.input if isinstance(m, ChatMessageAssistant)
        }
        assert len(retained_ids) == 1
        assert any(e.call_message_id == kept_reply for e in events)
        kept = [m.id for m in summary_call.input if m.role in ("assistant", "tool")]
        assert (
            kept
            == [m.id for m in next_call.input if m.role in ("assistant", "tool")][
                : len(kept)
            ]
        )

    # a reply sent back keeps its generated id (Google: or an edit of it); a
    # reordered reply isn't recognized and gets a fresh id, and so does the
    # compacted request's reply, which no earlier request held
    sent_replies = [
        m for e in model_events for m in e.input if isinstance(m, ChatMessageAssistant)
    ]
    for reply in sent_replies:
        derived = reply.id in generated or any(
            reply.id == edited_id(source, reply) for source in generated
        )
        if shape == "reordered" and reply.tool_calls and len(reply.tool_calls) > 1:
            assert not derived
        elif reply.id in retained_ids:
            assert not derived
        elif dialect == "google":
            assert derived
        else:
            assert reply.id in generated

    # the id Responses and Anthropic return is the generated reply's
    if dialect in ("responses", "anthropic"):
        assert returned_ids == [e.output.message.id for e in model_events]

    # every result is sent back after the reply proposing its call; Google
    # results of several calls of one function, and the calls of a reordered
    # reply or of the compacted request's reply, stay unlinked. A model may
    # repeat a call of the compacted request's reply after the summary; that
    # reply's answer was never placed, so the repeat may stay unlinked too
    sent_results = _sent_tool_messages(sample)
    kept_calls = [e.arguments for e in events if e.call_message_id == kept_reply]
    for event in events:
        assert _result_sent_later(sample, event), f"{event.result!r} wasn't sent"
        unlinked = (
            (shape == "reordered" and event.call_message_id in multi_call)
            or (dialect == "google" and event.call_message_id in multi_call)
            or (kept_reply is not None and event.call_message_id == kept_reply)
        )
        if unlinked:
            assert event.message_id is None
            continue
        if event.message_id is None and event.arguments in kept_calls:
            continue
        assert event.message_id is not None
        result, answered = sent_results[event.message_id]
        assert str(event.result) in result.text
        if dialect != "google":
            call_ids = [c.id for c in answered.tool_calls or []]
            assert result.tool_call_id in call_ids
    linked = [e.message_id for e in events if e.message_id is not None]
    assert len(set(linked)) == len(linked)


@pytest.mark.parametrize("dialect", get_args(HostDialect))
@pytest.mark.parametrize("shape", get_args(LiveHostShape))
def test_host_ids_with_scripted_calls(
    dialect: HostDialect, shape: LiveHostShape, tmp_path: Path
) -> None:
    """The live host-tool checks pass with a model scripted to make the calls a live model makes."""
    _run_live_host(dialect, shape, tmp_path, _scripted_host_model(shape))


@pytest.mark.parametrize("dialect", get_args(HostDialect))
@pytest.mark.parametrize("path", ["a", "b"])
def test_host_ids_with_a_scripted_reread_after_compaction(
    dialect: HostDialect, path: str, tmp_path: Path
) -> None:
    """The live checks allow a model to read a file again after the summary."""
    _run_live_host(
        dialect, "compacted", tmp_path, _scripted_host_model("compacted", path)
    )


@skip_if_no_openai
@pytest.mark.parametrize("shape", get_args(LiveHostShape))
def test_live_host_ids_completions(shape: LiveHostShape, tmp_path: Path) -> None:
    _run_live_host("completions", shape, tmp_path)


@skip_if_no_openai
@pytest.mark.parametrize("shape", get_args(LiveHostShape))
def test_live_host_ids_responses(shape: LiveHostShape, tmp_path: Path) -> None:
    _run_live_host("responses", shape, tmp_path)


@skip_if_no_anthropic
@pytest.mark.parametrize("shape", get_args(LiveHostShape))
def test_live_host_ids_anthropic(shape: LiveHostShape, tmp_path: Path) -> None:
    _run_live_host("anthropic", shape, tmp_path)


@skip_if_no_google
@pytest.mark.parametrize("shape", get_args(LiveHostShape))
def test_live_host_ids_google(shape: LiveHostShape, tmp_path: Path) -> None:
    _run_live_host("google", shape, tmp_path)


SERVER_WORK_PROMPT = (
    "Do two things in this same turn, issuing both tool calls before waiting "
    "for either result: (1) use code execution to run Python that writes the "
    "text 'seed-417' to /tmp/marker.txt and then prints the contents of "
    "/tmp/marker.txt; (2) call read_file with path 'a'. After you have both "
    "results, use code execution again to print /tmp/marker.txt, then reply "
    "with the single word done."
)


@agent
def server_work_scaffold(
    response_filter: ModelResponseFilter | None, replies: list[Any]
) -> Agent:
    """An Anthropic scaffold with code execution and a host tool, sending each reply back as received."""

    async def execute(state: AgentState) -> AgentState:
        bridge = SandboxAgentBridge(
            state=state,
            filter=None,
            retry_refusals=None,
            compaction=None,
            port=13131,
            model=None,
            bridged_tools={"host": {"read_file": read_file(_numbered_results())}},
            response_filter=response_filter,
        )
        [info] = declare("mcp__host__read_file")
        tools: list[dict[str, Any]] = [
            {"type": "code_execution_20250825", "name": "code_execution"},
            {
                "name": info.name,
                "description": info.description,
                "input_schema": info.parameters.model_dump(exclude_none=True),
            },
        ]
        history: list[dict[str, Any]] = [
            {"role": "user", "content": state.messages[0].text}
        ]
        for _ in range(6):
            message = await inspect_anthropic_api_request(
                {
                    "model": "inspect",
                    "max_tokens": 4096,
                    "messages": history,
                    "tools": tools,
                },
                None,
                internal_web_search_providers(),
                default_code_execution_providers(),
                bridge,
            )
            replies.append(message)
            history.append(
                {
                    "role": "assistant",
                    "content": [
                        block.model_dump(mode="json", exclude_none=True)
                        for block in message.content
                    ],
                }
            )
            calls = [b for b in message.content if b.type == "tool_use"]
            if not calls:
                if message.stop_reason == "pause_turn":
                    continue
                break
            outputs = await tg_collect(
                [
                    partial(
                        call_host_tool(bridge),
                        "host",
                        "read_file",
                        cast(JsonValue, b.input),
                    )
                    for b in calls
                ]
            )
            history.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": b.id,
                            "content": str(output),
                        }
                        for b, output in zip(calls, outputs)
                    ],
                }
            )
        return bridge.state

    return execute


def _filter_text(message: ChatMessageAssistant) -> None:
    for item in message.content:
        if isinstance(item, ContentText):
            item.text = f"{item.text} FILTERED"
            break


async def _edit_text_filter(
    model: Model, output: ModelOutput, generate_input: GenerateInput
) -> ModelOutput:
    _filter_text(output.message)
    return output


def _left_server_work_running(event: ModelEvent) -> bool:
    """Whether the Anthropic turn of `event` ended with server tool work still running.

    That is a server tool use with no result, in the response or among the
    output's completed items (a continued generation records its first
    response; work a continuation leaves running is not seen).
    """
    response = event.call.response if event.call is not None else None
    content = response.get("content") if response is not None else None
    if not isinstance(content, list):
        return False
    blocks = cast(list[dict[str, Any]], content)
    uses = {b["id"] for b in blocks if b["type"] == "server_tool_use"}
    results = {b["tool_use_id"] for b in blocks if b["type"].endswith("_tool_result")}
    completed = {
        c.id for c in event.output.message.content if isinstance(c, ContentToolUse)
    }
    return bool(uses - results - completed)


def _filtered_reply_id(event: ModelEvent) -> str:
    """The id of the output of `event` returned through `_edit_text_filter`.

    An unchanged reply keeps the output's id, as does a reply keeping server
    tool items of a turn that left server work running (that work replays from
    state kept under the output's id); any other changed reply gets an id
    derived from the output's.
    """
    output = event.output.message
    assert output.id is not None
    edited = output.model_copy(deep=True)
    _filter_text(edited)
    if edited.content == output.content:
        return output.id
    if any(
        isinstance(c, ContentToolUse) for c in output.content
    ) and _left_server_work_running(event):
        return output.id
    return edited_id(output.id, edited)


def test_filtered_reply_ids_follow_server_items(tmp_path: Path) -> None:
    """`_filtered_reply_id` names the id each filtered reply comes back under.

    The replies, parsed by the Anthropic provider so it records their replay
    state, cover its four cases: server tool items beside edited text, from a
    turn that left server work running and from one that didn't; a reply the
    filter leaves unchanged; and edited text only.
    """
    from anthropic.types import Message

    from inspect_ai.model._providers.anthropic import model_output_from_message

    name = "mcp__host__read_file"
    [info] = declare(name)

    def read(path: str) -> dict[str, Any]:
        return {
            "type": "tool_use",
            "id": f"toolu_{path}",
            "name": name,
            "input": {"path": path},
        }

    caller = {"type": "code_execution_20260120", "tool_id": "srvtoolu_ce"}
    turns: list[tuple[list[dict[str, Any]], str]] = [
        (
            [
                {"type": "text", "text": "Checking."},
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_ce",
                    "name": "code_execution",
                    "input": {"code": "print('seed-417')"},
                    "caller": {"type": "direct"},
                },
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_ws",
                    "name": "web_search",
                    "input": {"query": "seed"},
                    "caller": caller,
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_ws",
                    "content": [
                        {
                            "type": "web_search_result",
                            "title": "Seed",
                            "url": "https://example.com/seed",
                            "encrypted_content": "ENCRYPTED_CONTENT",
                        }
                    ],
                    "caller": caller,
                },
                read("a"),
            ],
            "tool_use",
        ),
        (
            [
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_done",
                    "name": "web_search",
                    "input": {"query": "seed"},
                    "caller": {"type": "direct"},
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_done",
                    "content": [],
                    "caller": {"type": "direct"},
                },
                {"type": "text", "text": "Searched."},
                read("b"),
            ],
            "tool_use",
        ),
        ([read("c")], "tool_use"),
        ([{"type": "text", "text": "done"}], "end_turn"),
    ]
    served: list[list[dict[str, Any]]] = []

    async def serve(*args: Any) -> ModelOutput:
        blocks, stop_reason = turns[len(served)]
        served.append(blocks)
        message = Message.model_validate(
            {
                "id": f"msg_{len(served)}",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "content": blocks,
                "stop_reason": stop_reason,
                "usage": {"input_tokens": 1, "output_tokens": 1},
                "container": {
                    "id": "container_1",
                    "expires_at": "2026-12-01T00:00:00Z",
                },
            }
        )
        output, _ = await model_output_from_message(
            client=None, model="claude-haiku-4-5", message=message, tools=[info]
        )
        output.usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
        return output

    replies: list[Any] = []
    sample = _live_sample(
        eval(
            Task(
                dataset=[Sample(input="go")],
                solver=server_work_scaffold(_edit_text_filter, replies),
            ),
            model=get_model("mockllm/model", custom_outputs=serve),
            log_dir=str(tmp_path),
            display="none",
        )[0]
    )
    # each event as the provider would record it, with its response
    events = [
        e.model_copy(
            update={"call": ModelCall.create(request={}, response={"content": blocks})}
        )
        for e, blocks in zip(
            [e for e in sample.events if isinstance(e, ModelEvent)], served, strict=True
        )
    ]
    outputs = [e.output.message.id for e in events]

    assert [_left_server_work_running(e) for e in events] == [True, False, False, False]
    expected = [_filtered_reply_id(e) for e in events]
    assert [r.id for r in replies] == expected
    assert expected[0] == outputs[0]
    assert expected[1] != outputs[1]
    assert expected[2] == outputs[2]
    assert expected[3] != outputs[3]


@skip_if_no_anthropic
@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "text_filter"])
def test_live_anthropic_pending_server_work_ids(filtered: bool, tmp_path: Path) -> None:
    """A reply that leaves code execution pending beside a host call, sent back as received.

    Anthropic replays the pending work from state keyed by the reply's id, so
    the reply must keep its generated id. A response filter that edits the
    text gives the reply an edit id and drops the pending work, which has no
    content item for the filter to keep.
    """
    replies: list[Any] = []
    sample = _live_sample(
        eval(
            Task(
                dataset=[Sample(input=SERVER_WORK_PROMPT)],
                solver=server_work_scaffold(
                    _edit_text_filter if filtered else None, replies
                ),
            ),
            model="anthropic/claude-haiku-4-5",
            log_dir=str(tmp_path),
            display="plain",
        )[0]
    )
    model_events = [e for e in sample.events if isinstance(e, ModelEvent)]

    # the first generation leaves code execution pending beside the host call
    first, second = replies[0], replies[1]
    assert model_events[0].call is not None
    response = cast(dict[str, Any], model_events[0].call.response)
    [pending] = [b["id"] for b in response["content"] if b["type"] == "server_tool_use"]
    assert [
        b["type"] for b in response["content"] if b["type"].endswith("_result")
    ] == []
    assert [b.type for b in first.content if b.type == "tool_use"] == ["tool_use"]
    assert first.stop_reason == "tool_use"

    # the reply comes back under the id it was returned with: the generated
    # one, or with the filter an edit of it
    generated = model_events[0].output.message
    assert generated.id is not None
    [sent] = [m for m in model_events[1].input if isinstance(m, ChatMessageAssistant)]
    assert sent.id == first.id
    if filtered:
        assert sent.text.endswith("FILTERED")
        assert sent.id == edited_id(generated.id, sent) != generated.id
    else:
        assert sent.id == generated.id
    # later replies come back under their output's id, or with the filter
    # under the id `_filtered_reply_id` gives
    assert [r.id for r in replies[1:]] == [
        _filtered_reply_id(e) if filtered else e.output.message.id
        for e in model_events[1:]
    ]

    # the continuation replays the pending work only under the generated id
    assert model_events[1].call is not None
    request = cast(dict[str, Any], model_events[1].call.request)
    [request_reply] = [m for m in request["messages"] if m["role"] == "assistant"]
    replayed = [
        b["id"] for b in request_reply["content"] if b["type"] == "server_tool_use"
    ]
    resumed = getattr(second.content[0], "tool_use_id", None) == pending
    shown = [b.id for b in first.content if b.type == "server_tool_use"]
    if filtered:
        assert shown == replayed == [] and not resumed
    else:
        assert shown == replayed == [pending] and resumed

    # the host call links to its proposing output and to its result
    [event] = [e for e in sample.events if isinstance(e, ToolEvent)]
    assert event.call_message_id == generated.id
    assert tool_event_producers(sample) == [1]
    _assert_linked(sample, [event])

    # a filtered reply keeping server tool items of a turn that left server
    # work running keeps the output's id (whether a later reply does depends
    # on the model)
    kept_output_ids = {
        e.output.message.id
        for e in model_events
        if e.output.message.id is not None
        and any(isinstance(c, ContentToolUse) for c in e.output.message.content)
        and _left_server_work_running(e)
    }
    violations = message_id_violations(sample)
    if filtered:
        assert all(any(id in v for id in kept_output_ids) for v in violations)
    else:
        assert not violations


# ---------------------------------------------------------------------------
# agent tool call ids: the log records the id the agent received for each call
# ---------------------------------------------------------------------------

BridgeKind = Literal["in_process", "sandbox"]
CallIdShape = Literal[
    "sequential",
    "retried",
    "retried_same_call",
    "concurrent",
    "concurrent_same_call",
    "two_bridges",
]


def _read(path: str, id: str = "null") -> ModelOutput:
    return tool_calls_output(
        ToolCall(id=id, function="read_file", arguments={"path": path})
    )


def _shape_bridge(kind: BridgeKind, model: Model) -> AgentBridge:
    if kind == "sandbox":
        return _counted_host_bridge(model)
    return AgentBridge(AgentState(messages=[]), model_aliases={"inspect": model})


class _ReceivingScaffold:
    """A scaffold answering each call itself with `<path> result`, noting the id it received each path's call under."""

    def __init__(self, dialect: HostDialect) -> None:
        self.dialect = dialect
        self.received: dict[str, set[str]] = {}

    def conversation(self, prompt: str = "Read.") -> _HostConversation:
        return _HostConversation(self.dialect, prompt, declare("read_file")[0])

    async def turn(
        self, conversation: _HostConversation, bridge: AgentBridge, answer: bool = True
    ) -> bool:
        """Send `conversation`; unless `answer`, drop the reply, as a client does a lost response."""
        history = list(conversation.history)
        calls = await conversation.request(bridge)
        if self.dialect == "google":
            parts = conversation.history[-1]["parts"]
            ids = [p["functionCall"]["id"] for p in parts if "functionCall" in p]
        else:
            ids = [call_id for call_id, _ in calls]
        for call_id, (_, arguments) in zip(ids, calls, strict=True):
            self.received.setdefault(arguments["path"], set()).add(call_id)
        if not answer:
            conversation.history = history
        elif calls:
            conversation.results(calls, [f"{a['path']} result" for _, a in calls])
        return bool(calls)

    async def loop(self, conversation: _HostConversation, bridge: AgentBridge) -> None:
        while await self.turn(conversation, bridge):
            pass


async def _run_shape(
    shape: CallIdShape, scaffold: _ReceivingScaffold, kind: BridgeKind
) -> None:
    def bridge(*outputs: ModelOutput) -> AgentBridge:
        model = get_model("mockllm/model", custom_outputs=list(outputs))
        return _shape_bridge(kind, model)

    done = ModelOutput.from_content("mockllm/model", "Done.")
    match shape:
        case "sequential":
            # "null" again for another call in a later turn
            await scaffold.loop(
                scaffold.conversation(), bridge(_read("a"), _read("b"), done)
            )
        case "retried" | "retried_same_call":
            # each request sent twice, the first response lost
            retry = _read("a") if shape == "retried_same_call" else _read("b")
            shared_bridge = bridge(_read("a"), retry, done, done)
            conversation = scaffold.conversation()
            await scaffold.turn(conversation, shared_bridge, answer=False)
            await scaffold.turn(conversation, shared_bridge)
            await scaffold.turn(conversation, shared_bridge, answer=False)
            await scaffold.turn(conversation, shared_bridge)
        case "concurrent" | "concurrent_same_call":
            # two of the agent's conversations proposing under "null" at once
            other = _read("a") if shape == "concurrent_same_call" else _read("b")
            shared_bridge = bridge(_read("a"), other, done, done)
            first, second = scaffold.conversation(), scaffold.conversation()
            await tg_collect(
                [
                    partial(scaffold.loop, first, shared_bridge),
                    partial(scaffold.loop, second, shared_bridge),
                ]
            )
        case "two_bridges":
            # agents run one after the other, each with its own bridge
            await scaffold.loop(
                scaffold.conversation("Read, first."), bridge(_read("a"), done)
            )
            await scaffold.loop(
                scaffold.conversation("Read, second."),
                bridge(_read("b"), _read("c"), _read("d"), done),
            )


def _assert_logged_as_received(
    events: Sequence[Event], received: dict[str, set[str]]
) -> list[ModelEvent]:
    """Each logged call's id as the agent received it (`agent_tool_call_ids`, else the model's) is the id the scaffold noted for it, and a tool message under it in its conversation (by prompt) answers it; returns the events that record `agent_tool_call_ids`."""
    model_events = [e for e in events if isinstance(e, ModelEvent)]
    received_paths: dict[tuple[str, str], set[str]] = {}
    recorded: list[ModelEvent] = []
    for event in model_events:
        calls = event.output.message.tool_calls or []
        model_ids = [call.id for call in calls]
        if event.agent_tool_call_ids is not None:
            recorded.append(event)
            assert len(event.agent_tool_call_ids) == len(calls)
            assert event.agent_tool_call_ids != model_ids
        for call, received_id in zip(calls, event.agent_tool_call_ids or model_ids):
            path = call.arguments["path"]
            assert received_id in received[path]
            received_paths.setdefault((event.input[0].text, received_id), set()).add(
                path
            )
    for event in model_events:
        for message in event.input:
            if isinstance(message, ChatMessageTool) and message.error is None:
                assert message.tool_call_id is not None
                [path] = received_paths[(event.input[0].text, message.tool_call_id)]
                assert f"{path} result" in message.text
    return recorded


@pytest.mark.parametrize("shape", get_args(CallIdShape))
@pytest.mark.parametrize("kind", get_args(BridgeKind))
@pytest.mark.parametrize("dialect", get_args(HostDialect))
async def test_the_log_records_the_id_the_agent_received_for_each_call(
    dialect: HostDialect, kind: BridgeKind, shape: CallIdShape
) -> None:
    """A call the agent received under a fresh id, as when the model reused `"null"` for another call, is logged with that id (`ModelEvent.agent_tool_call_ids`); the result under it is that call's.

    The same call proposed again under its id reaches the agent under it, so
    the log records nothing for it: the agent received the model's id.
    """
    scaffold = _ReceivingScaffold(dialect)
    with recorded_transcript() as recorded:
        await _run_shape(shape, scaffold, kind)
    renamed = _assert_logged_as_received(recorded.events, scaffold.received)
    renamed_paths = [
        (event.output.message.tool_calls or [])[0].arguments["path"]
        for event in renamed
    ]
    match shape:
        case "sequential" | "retried":
            assert renamed_paths == ["b"]
        case "concurrent":
            # whichever was proposed second
            assert renamed_paths in (["a"], ["b"])
        case "two_bridges":
            # the first bridge keeps "null" for a, the second for b
            assert renamed_paths == ["c", "d"]
        case "retried_same_call" | "concurrent_same_call":
            assert renamed_paths == [] and scaffold.received == {"a": {"null"}}
    assert all(len(ids) == 1 for ids in scaffold.received.values()) or shape in (
        "retried_same_call",
        "concurrent_same_call",
    )


@approver(name="test_bridge_reject_path")
def path_rejecting_approver(path: str) -> Approver:
    async def approve(
        message: str,
        call: ToolCall,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Approval:
        if call.arguments.get("path") == path:
            return Approval(decision="reject", explanation="Not that file.")
        return Approval(decision="approve")

    return approve


@pytest.mark.parametrize("dialect", get_args(HostDialect))
async def test_a_rejected_turn_records_the_ids_its_rejections_carry(
    dialect: HostDialect,
) -> None:
    """A rejected call under a fresh id is logged with it: the rejection the model is sent next carries that id, though the agent never received the call."""
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            _read("a"),
            _read("b"),
            ModelOutput.from_content("mockllm/model", "Done."),
        ],
    )
    bridge = AgentBridge(
        AgentState(messages=[]),
        model_aliases={"inspect": model},
        approval=[ApprovalPolicy(path_rejecting_approver("b"), "*")],
    )
    scaffold = _ReceivingScaffold(dialect)
    with recorded_transcript() as recorded:
        await scaffold.loop(scaffold.conversation(), bridge)
    first, rejected, retried = [e for e in recorded.events if isinstance(e, ModelEvent)]
    assert first.agent_tool_call_ids is None
    assert rejected.agent_tool_call_ids is not None
    [rejected_id] = rejected.agent_tool_call_ids
    assert rejected_id != "null" and "b" not in scaffold.received
    [rejection] = [
        m
        for m in retried.input
        if isinstance(m, ChatMessageTool) and m.tool_call_id == rejected_id
    ]
    assert rejection.error is not None
    assert "Not that file." in rejection.error.message


@agent
def receiving_scaffold(dialect: HostDialect) -> Agent:
    """The `sequential` shape through an in-process bridge in a sample."""

    async def execute(state: AgentState) -> AgentState:
        scaffold = _ReceivingScaffold(dialect)
        async with agent_bridge(state) as bridge:
            await scaffold.loop(scaffold.conversation(), bridge)
        store().set(
            "received", {path: sorted(ids) for path, ids in scaffold.received.items()}
        )
        return state

    return execute


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_agent_tool_call_ids_round_trip_through_the_log(
    log_format: Literal["eval", "json"], tmp_path: Path
) -> None:
    """The agent tool call ids are read back as written, and an event recording none is written without the field."""
    [log] = eval(
        Task(dataset=[Sample(input="Read.")], solver=receiving_scaffold("completions")),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                _read("a"),
                _read("b"),
                ModelOutput.from_content("mockllm/model", "Done."),
            ],
        ),
        log_dir=str(tmp_path),
        log_format=log_format,
    )
    assert log.status == "success", log.error
    assert log.samples
    written = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
    read = read_eval_log(log.location)
    assert read.samples
    sample = resolve_sample_attachments(read.samples[0], "full")
    events = [e for e in sample.events if isinstance(e, ModelEvent)]
    assert [e.agent_tool_call_ids for e in events] == [
        e.agent_tool_call_ids for e in written
    ]
    [_, renamed, _] = events
    assert renamed.agent_tool_call_ids is not None
    [received_id] = renamed.agent_tool_call_ids
    received = {
        path: set(ids)
        for path, ids in cast(dict[str, list[str]], sample.store["received"]).items()
    }
    assert received == {"a": {"null"}, "b": {received_id}}
    _assert_logged_as_received(sample.events, received)
    for event in events:
        dumped = event.model_dump(exclude_none=True)
        assert ("agent_tool_call_ids" in dumped) is (event is renamed)


def test_logs_written_before_agent_tool_call_ids_read_without_them() -> None:
    """A log written before the field reads with no agent tool call ids, and its model events serialize as they were written."""
    path = (
        Path(__file__).parents[1]
        / "sentinel"
        / "fixtures"
        / "bridged_approval_scaffold_name_modify.json"
    )
    raw = json.loads(path.read_text())
    log = read_eval_log(str(path))
    assert log.samples
    [raw_sample] = raw["samples"]
    raw_events = [e for e in raw_sample["events"] if e["event"] == "model"]
    events = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
    assert events and len(events) == len(raw_events)
    assert any(e.requested_model is not None for e in events)
    for event, raw_event in zip(events, raw_events):
        assert event.agent_tool_call_ids is None
        assert (
            event.model_dump(mode="json", exclude_none=True).keys() == raw_event.keys()
        )
