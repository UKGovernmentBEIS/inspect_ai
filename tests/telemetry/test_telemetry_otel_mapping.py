import json
from typing import get_args

import pytest

from inspect_ai._telemetry.otel._mapping import (
    _EVENT_HANDLING,
    CAPTURE_CONTENT_ENV,
    SampleIds,
    SpanInfo,
    capture_content,
    common_attributes,
    model_attributes,
    model_span_name,
    nearest_agent_span_id,
    sample_attributes,
    sample_limit_attributes,
    sandbox_attributes,
    sandbox_event_name,
    score_attributes,
    span_attributes,
    span_name,
    span_start_attributes,
    tool_call_attributes,
)
from inspect_ai.event import (
    Event,
    ModelEvent,
    SampleLimitEvent,
    SandboxEvent,
    ScoreEvent,
    ToolEvent,
)
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
)
from inspect_ai.scorer import Score
from inspect_ai.tool import ToolCall, ToolCallError

IDS = SampleIds(
    sample_uuid="uuid-1",
    eval_id="eval-1",
    run_id="run-1",
    eval_set_id=None,
    sample_id=7,
    epoch=2,
    task_name="demo",
)

SPANS = {
    "solvers": SpanInfo("solvers", None, "solvers", "solvers"),
    "supervisor": SpanInfo("supervisor", "solvers", "supervisor", "agent"),
    "handoff": SpanInfo("handoff", "supervisor", "researcher", "handoff"),
    "transfer": SpanInfo("transfer", "handoff", "transfer_to_researcher", "tool"),
    "researcher": SpanInfo("researcher", "transfer", "researcher", "agent"),
    "lookup": SpanInfo("lookup", "researcher", "lookup", "tool"),
}


def test_span_names_follow_genai_operations() -> None:
    assert span_name(SPANS["supervisor"]) == "invoke_agent supervisor"
    assert span_name(SPANS["lookup"]) == "execute_tool lookup"
    assert span_name(SPANS["handoff"]) == "researcher"
    assert span_name(SPANS["solvers"]) == "solvers"


def test_nearest_agent_span() -> None:
    assert nearest_agent_span_id("lookup", SPANS) == "researcher"
    assert nearest_agent_span_id("researcher", SPANS) == "researcher"
    assert nearest_agent_span_id("transfer", SPANS) == "supervisor"
    assert nearest_agent_span_id("solvers", SPANS) is None
    assert nearest_agent_span_id("unknown", SPANS) is None
    assert nearest_agent_span_id(None, SPANS) is None


def test_nearest_agent_span_stops_on_a_cycle() -> None:
    spans = {
        "a": SpanInfo("a", "b", "a", "solver"),
        "b": SpanInfo("b", "a", "b", "solver"),
    }
    assert nearest_agent_span_id("a", spans) is None


def test_agent_span_attributes() -> None:
    attributes = span_attributes(SPANS["researcher"], "supervisor")
    assert attributes == {
        "inspect.span.id": "researcher",
        "inspect.span.type": "agent",
        "inspect.span.parent_id": "transfer",
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": "researcher",
        "inspect.agent.parent_span_id": "supervisor",
    }


def test_tool_and_plain_span_attributes() -> None:
    assert span_attributes(SPANS["lookup"], None) == {
        "inspect.span.id": "lookup",
        "inspect.span.type": "tool",
        "inspect.span.parent_id": "researcher",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "lookup",
    }
    assert span_attributes(SPANS["solvers"], None) == {
        "inspect.span.id": "solvers",
        "inspect.span.type": "solvers",
    }
    assert span_start_attributes(SPANS["solvers"], None)["inspect.span.name"] == (
        "solvers"
    )


def test_common_and_sample_attributes() -> None:
    assert common_attributes(IDS, "agent-1") == {
        "inspect.sample.uuid": "uuid-1",
        "inspect.eval.id": "eval-1",
        "inspect.epoch": 2,
        "inspect.agent.span_id": "agent-1",
    }
    no_epoch = IDS._replace(epoch=None)
    assert common_attributes(no_epoch, None) == {
        "inspect.sample.uuid": "uuid-1",
        "inspect.eval.id": "eval-1",
    }
    assert sample_attributes(IDS) == {
        "inspect.sample.uuid": "uuid-1",
        "inspect.eval.id": "eval-1",
        "inspect.epoch": 2,
        "inspect.run.id": "run-1",
        "inspect.sample.id": "7",
        "inspect.task.name": "demo",
    }


def _model_event(error: str | None = None) -> ModelEvent:
    output = ModelOutput.for_tool_call(
        "openai/gpt-4o", "lookup", {"query": "x"}, tool_call_id="call-1"
    )
    output.model = "gpt-4o-2024-08-06"
    output.usage = ModelUsage(
        input_tokens=10, output_tokens=5, total_tokens=15, input_tokens_cache_read=3
    )
    return ModelEvent(
        model="openai/gpt-4o",
        role="red_team",
        input=[
            ChatMessageUser(content="Find x"),
            ChatMessageAssistant(
                content="",
                tool_calls=[ToolCall(id="call-0", function="lookup", arguments={})],
            ),
            ChatMessageTool(content="found", tool_call_id="call-0", function="lookup"),
        ],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(temperature=0.5, max_tokens=100),
        output=output,
        error=error,
    )


def test_model_span() -> None:
    event = _model_event()
    assert model_span_name(event) == "chat gpt-4o"
    assert model_attributes(event, content=False) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": "gpt-4o",
        "inspect.model.name": "openai/gpt-4o",
        "inspect.model.role": "red_team",
        "gen_ai.request.temperature": 0.5,
        "gen_ai.request.max_tokens": 100,
        "gen_ai.response.model": "gpt-4o-2024-08-06",
        "gen_ai.response.finish_reasons": ["tool_calls"],
        "gen_ai.usage.input_tokens": 10,
        "gen_ai.usage.output_tokens": 5,
        "gen_ai.usage.cache_read.input_tokens": 3,
    }


def test_model_span_content() -> None:
    attributes = model_attributes(_model_event(error="overloaded"), content=True)
    assert attributes["error.type"] == "_OTHER"
    assert isinstance(attributes["gen_ai.input.messages"], str)
    assert json.loads(attributes["gen_ai.input.messages"]) == [
        {"role": "user", "parts": [{"type": "text", "content": "Find x"}]},
        {
            "role": "assistant",
            "parts": [
                {"type": "tool_call", "id": "call-0", "name": "lookup", "arguments": {}}
            ],
        },
        {
            "role": "tool",
            "parts": [
                {"type": "tool_call_response", "id": "call-0", "response": "found"}
            ],
        },
    ]
    assert isinstance(attributes["gen_ai.output.messages"], str)
    output = json.loads(attributes["gen_ai.output.messages"])
    assert output[0]["finish_reason"] == "tool_calls"
    assert output[0]["parts"][-1]["name"] == "lookup"


def test_tool_call_attributes() -> None:
    event = ToolEvent(
        id="call-1",
        function="bash",
        arguments={"cmd": "ls"},
        result="a\nb",
        error=ToolCallError("timeout", "Command timed out"),
        span_id="agent-1",
    )
    assert tool_call_attributes(event, content=False) == {
        "gen_ai.tool.name": "bash",
        "gen_ai.tool.call.id": "call-1",
        "inspect.span.id": "agent-1",
        "error.type": "timeout",
    }
    with_content = tool_call_attributes(event, content=True)
    assert with_content["gen_ai.tool.call.arguments"] == '{"cmd": "ls"}'
    assert with_content["gen_ai.tool.call.result"] == "a\nb"
    assert with_content["inspect.tool.error.message"] == "Command timed out"


def test_handoff_tool_call_attributes() -> None:
    event = ToolEvent(
        id="call-2",
        function="transfer_to_researcher",
        arguments={},
        agent="researcher",
        span_id="agent-1",
    )
    attributes = tool_call_attributes(event, content=False)
    assert attributes["inspect.tool.agent"] == "researcher"
    assert "error.type" not in attributes


def test_sandbox_exec_attributes() -> None:
    event = SandboxEvent(
        action="exec",
        cmd="bash --login -c 'echo hi'",
        result=0,
        span_id="tool-1",
        metadata={"exec_marker": "ab" * 16, "host_pid": 4242},
    )
    assert sandbox_event_name(event) == "inspect.sandbox.exec"
    assert sandbox_attributes(event, content=False) == {
        "inspect.span.id": "tool-1",
        "process.exit.code": 0,
        "inspect.exec.marker": "ab" * 16,
        "inspect.exec.host_pid": 4242,
    }
    assert (
        sandbox_attributes(event, content=True)["process.command_line"]
        == "bash --login -c 'echo hi'"
    )


def test_sandbox_file_attributes_without_telemetry_metadata() -> None:
    event = SandboxEvent(action="read_file", file="/tmp/x", span_id="tool-1")
    assert sandbox_event_name(event) == "inspect.sandbox.read_file"
    assert sandbox_attributes(event, content=True) == {
        "inspect.span.id": "tool-1",
        "file.path": "/tmp/x",
    }


@pytest.mark.parametrize(
    "value,expected",
    [
        (1, {"gen_ai.evaluation.score.value": 1.0}),
        (0.25, {"gen_ai.evaluation.score.value": 0.25}),
        ("C", {"gen_ai.evaluation.score.label": "C"}),
        (True, {"gen_ai.evaluation.score.label": "true"}),
        ({"a": 1}, {"gen_ai.evaluation.score.label": '{"a": 1}'}),
    ],
)
def test_score_attributes(
    value: str | int | float | bool, expected: dict[str, object]
) -> None:
    event = ScoreEvent(score=Score(value=value, explanation="why"), scorer="includes")
    assert score_attributes(event, content=False) == {
        "gen_ai.evaluation.name": "includes",
        **expected,
    }
    assert score_attributes(event, content=True)["gen_ai.evaluation.explanation"] == (
        "why"
    )


def test_sample_limit_attributes() -> None:
    event = SampleLimitEvent(type="message", message="Message limit reached", limit=10)
    assert sample_limit_attributes(event) == {
        "inspect.limit.type": "message",
        "inspect.limit.message": "Message limit reached",
        "inspect.limit.value": 10,
    }


@pytest.mark.parametrize(
    "value,expected", [("true", True), ("TRUE", True), ("1", False), ("", False)]
)
def test_capture_content_follows_otel_setting(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv(CAPTURE_CONTENT_ENV, value)
    assert capture_content() is expected


def test_every_event_type_is_mapped_or_skipped() -> None:
    # A new Inspect event type fails this until the exporter handles or skips it.
    event_types = set(get_args(Event))
    assert len(event_types) == len(get_args(Event))
    assert sorted(t.__name__ for t in event_types - _EVENT_HANDLING.keys()) == []
    assert sorted(t.__name__ for t in _EVENT_HANDLING.keys() - event_types) == []
