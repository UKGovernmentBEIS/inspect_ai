import logging
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import pytest
from opentelemetry.sdk._logs import ReadableLogRecord
from opentelemetry.sdk._logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode

from inspect_ai._telemetry._ids import (
    otel_sample_span_id,
    otel_span_id,
    otel_trace_id,
    traceparent,
)
from inspect_ai._telemetry.otel import _hooks as otel_hooks
from inspect_ai._telemetry.otel import _mapping
from inspect_ai._telemetry.otel._exporter import SampleTraceExporter
from inspect_ai._telemetry.otel._hooks import (
    OTEL_ENABLED_ENV,
    OTelHooks,
    otel_enabled,
    register_otel_hooks,
)
from inspect_ai._telemetry.otel._mapping import SampleIds
from inspect_ai._util.error import EvalError
from inspect_ai.event import (
    ErrorEvent,
    Event,
    InfoEvent,
    ModelEvent,
    SampleLimitEvent,
    SandboxEvent,
    ScoreEvent,
    SpanBeginEvent,
    SpanEndEvent,
    ToolEvent,
)
from inspect_ai.hooks._hooks import get_all_hooks
from inspect_ai.model import GenerateConfig, ModelOutput
from inspect_ai.scorer import Score

UUID = "sample-uuid-1"
IDS = SampleIds(
    sample_uuid=UUID,
    eval_id="eval-1",
    run_id="run-1",
    eval_set_id=None,
    sample_id="france",
    epoch=1,
    task_name="demo",
)
T0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
T0_NS = int(T0.timestamp()) * 10**9


class Exported(NamedTuple):
    exporter: SampleTraceExporter
    spans: InMemorySpanExporter
    logs: InMemoryLogRecordExporter

    def finished_spans(self) -> list[ReadableSpan]:
        return list(self.spans.get_finished_spans())

    def span(self, name: str) -> ReadableSpan:
        matches = [s for s in self.finished_spans() if s.name == name]
        assert len(matches) == 1, [s.name for s in self.finished_spans()]
        return matches[0]

    def records(self, *event_names: str) -> list[ReadableLogRecord]:
        return [
            r
            for r in self.logs.get_finished_logs()
            if not event_names or r.log_record.event_name in event_names
        ]


@pytest.fixture
def exported() -> Iterator[Exported]:
    spans = InMemorySpanExporter()
    logs = InMemoryLogRecordExporter()
    exporter = SampleTraceExporter(
        SimpleSpanProcessor(spans), SimpleLogRecordProcessor(logs)
    )
    exporter.sample_started(IDS, T0_NS)
    yield Exported(exporter, spans, logs)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def begin(id: str, parent: str | None, name: str, type: str, t: float) -> Event:
    return SpanBeginEvent(
        id=id, parent_id=parent, name=name, type=type, timestamp=at(t)
    )


def end(id: str, t: float) -> Event:
    return SpanEndEvent(id=id, timestamp=at(t))


def send(exported: Exported, *events: Event) -> None:
    for event in events:
        exported.exporter.event(UUID, event)


def span_id(inspect_span_id: str) -> int:
    return int(otel_span_id(UUID, inspect_span_id), 16)


def model_event(span: str, t: float) -> ModelEvent:
    return ModelEvent(
        model="mockllm/model",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput.from_content("mockllm/model", "hi"),
        span_id=span,
        timestamp=at(t),
        completed=at(t + 0.5),
    )


def test_span_tree_uses_derived_ids(exported: Exported) -> None:
    send(
        exported,
        begin("solvers", None, "solvers", "solvers", 1),
        begin("agent", "solvers", "researcher", "agent", 2),
        begin("tool", "agent", "lookup", "tool", 3),
        end("tool", 4),
        end("agent", 5),
        end("solvers", 6),
    )
    exported.exporter.sample_ended(UUID, None, T0_NS + 7 * 10**9)
    root = exported.span("inspect.sample")
    tool = exported.span("execute_tool lookup")
    agent = exported.span("invoke_agent researcher")
    solvers = exported.span("solvers")

    trace_id = int(otel_trace_id(UUID), 16)
    assert {s.context.trace_id for s in exported.finished_spans()} == {trace_id}
    assert root.context.span_id == int(otel_sample_span_id(UUID), 16)
    assert root.parent is None
    assert solvers.parent is not None and solvers.parent.span_id == root.context.span_id
    assert agent.parent is not None and agent.parent.span_id == span_id("solvers")
    assert tool.parent is not None and tool.parent.span_id == span_id("agent")
    assert tool.context.span_id == span_id("tool")
    # An exec in the tool gets this TRACEPARENT, so its spans join the trace here.
    assert traceparent(UUID, "tool") == (
        f"00-{tool.context.trace_id:032x}-{tool.context.span_id:016x}-01"
    )
    assert tool.start_time == T0_NS + 3 * 10**9
    assert tool.end_time == T0_NS + 4 * 10**9
    assert root.start_time == T0_NS and root.end_time == T0_NS + 7 * 10**9


def test_agent_span_attributes(exported: Exported) -> None:
    send(
        exported,
        begin("sup", None, "supervisor", "agent", 1),
        begin("tool", "sup", "transfer", "tool", 2),
        begin("res", "tool", "researcher", "agent", 3),
        end("res", 4),
        end("tool", 5),
        end("sup", 6),
    )
    researcher = exported.span("invoke_agent researcher").attributes or {}
    assert researcher["gen_ai.agent.name"] == "researcher"
    assert researcher["inspect.agent.span_id"] == "res"
    assert researcher["inspect.agent.parent_span_id"] == "sup"
    assert researcher["inspect.sample.uuid"] == UUID
    tool = exported.span("execute_tool transfer").attributes or {}
    assert tool["inspect.agent.span_id"] == "sup"


def test_span_with_unknown_parent_goes_under_sample(exported: Exported) -> None:
    send(exported, begin("child", "init", "probe", "solver", 1), end("child", 2))
    exported.exporter.sample_ended(UUID, None, T0_NS + 3 * 10**9)
    child = exported.span("probe")
    assert child.parent is not None
    assert child.parent.span_id == exported.span("inspect.sample").context.span_id
    assert (child.attributes or {})["inspect.span.parent_id"] == "init"


def test_model_span_is_exported_once(exported: Exported) -> None:
    send(exported, begin("agent", None, "researcher", "agent", 1))
    event = model_event("agent", 2)
    send(exported, event, event, end("agent", 3))
    model = exported.span("chat model")
    assert model.parent is not None and model.parent.span_id == span_id("agent")
    assert model.start_time == T0_NS + 2 * 10**9
    assert model.end_time == T0_NS + int(2.5 * 10**9)
    assert (model.attributes or {})["inspect.agent.span_id"] == "agent"


def test_model_error_sets_status(exported: Exported) -> None:
    event = model_event("missing", 1)
    event.error = "overloaded"
    send(exported, event)
    model = exported.span("chat model")
    assert model.status.status_code == StatusCode.ERROR
    assert model.status.description == "overloaded"


def test_start_records_come_before_spans_end(exported: Exported) -> None:
    send(
        exported,
        begin("agent", None, "researcher", "agent", 1),
        begin("tool", "agent", "lookup", "tool", 2),
    )
    assert exported.finished_spans() == []
    sample, agent, tool = (r.log_record for r in exported.records())
    assert sample.event_name == "inspect.sample.start"
    assert sample.span_id == int(otel_sample_span_id(UUID), 16)
    assert sample.timestamp == T0_NS
    assert (sample.attributes or {})["inspect.sample.id"] == "france"
    assert agent.event_name == "inspect.span.start"
    assert agent.span_id == span_id("agent")
    assert agent.timestamp == T0_NS + 10**9
    assert dict(agent.attributes or {}) == {
        "inspect.sample.uuid": UUID,
        "inspect.eval.id": "eval-1",
        "inspect.epoch": 1,
        "inspect.agent.span_id": "agent",
        "inspect.span.id": "agent",
        "inspect.span.type": "agent",
        "inspect.span.name": "researcher",
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": "researcher",
    }
    assert tool.span_id == span_id("tool")
    assert (tool.attributes or {})["gen_ai.tool.name"] == "lookup"
    assert (tool.attributes or {})["inspect.span.parent_id"] == "agent"


def test_sandbox_exec_is_an_event_on_its_span(exported: Exported) -> None:
    exec_event = SandboxEvent(
        action="exec",
        cmd="echo hi",
        result=0,
        span_id="tool",
        timestamp=at(3),
        metadata={"exec_marker": "ab" * 16, "host_pid": 4242},
    )
    send(
        exported,
        begin("agent", None, "researcher", "agent", 1),
        begin("tool", "agent", "bash", "tool", 2),
        exec_event,
        end("tool", 4),
        end("agent", 5),
    )
    (event,) = exported.span("execute_tool bash").events
    assert event.name == "inspect.sandbox.exec"
    assert event.timestamp == T0_NS + 3 * 10**9
    assert dict(event.attributes or {}) == {
        "inspect.sample.uuid": UUID,
        "inspect.eval.id": "eval-1",
        "inspect.epoch": 1,
        "inspect.agent.span_id": "agent",
        "inspect.span.id": "tool",
        "process.exit.code": 0,
        "inspect.exec.marker": "ab" * 16,
        "inspect.exec.host_pid": 4242,
    }


def test_sandbox_event_outside_known_spans_goes_on_sample(exported: Exported) -> None:
    send(exported, SandboxEvent(action="exec", cmd="id", result=0, span_id="init"))
    exported.exporter.sample_ended(UUID, None, T0_NS + 10**9)
    (event,) = exported.span("inspect.sample").events
    assert (event.attributes or {})["inspect.span.id"] == "init"


def test_tool_and_score_log_records(exported: Exported) -> None:
    send(
        exported,
        begin("agent", None, "researcher", "agent", 1),
        ToolEvent(
            id="call-1",
            function="lookup",
            arguments={"query": "x"},
            span_id="agent",
            timestamp=at(2),
        ),
        end("agent", 3),
        ScoreEvent(score=Score(value=1), scorer="includes", span_id="scorer"),
    )
    tool, score = (
        r.log_record
        for r in exported.records("inspect.tool.call", "gen_ai.evaluation.result")
    )
    assert tool.event_name == "inspect.tool.call"
    assert tool.timestamp == T0_NS + 2 * 10**9
    assert tool.span_id == span_id("agent")
    assert tool.trace_id == int(otel_trace_id(UUID), 16)
    assert dict(tool.attributes or {}) == {
        "inspect.sample.uuid": UUID,
        "inspect.eval.id": "eval-1",
        "inspect.epoch": 1,
        "inspect.agent.span_id": "agent",
        "gen_ai.tool.name": "lookup",
        "gen_ai.tool.call.id": "call-1",
        "inspect.span.id": "agent",
    }
    assert score.event_name == "gen_ai.evaluation.result"
    assert (score.attributes or {})["gen_ai.evaluation.score.value"] == 1.0
    # The scorer span wasn't seen, so the record is on the sample's span.
    assert score.span_id == int(otel_sample_span_id(UUID), 16)


def test_errors_and_limits_mark_the_sample(exported: Exported) -> None:
    send(
        exported,
        SampleLimitEvent(type="message", message="limit", limit=3, timestamp=at(1)),
        ErrorEvent(
            error=EvalError(message="boom", traceback="tb", traceback_ansi="tb")
        ),
    )
    exported.exporter.sample_ended(UUID, "boom", T0_NS + 2 * 10**9)
    root = exported.span("inspect.sample")
    assert root.status.status_code == StatusCode.ERROR
    assert root.status.description == "boom"
    assert [e.name for e in root.events] == ["inspect.sample.limit", "exception"]


def test_sample_end_closes_open_spans(exported: Exported) -> None:
    send(exported, begin("solvers", None, "solvers", "solvers", 1))
    exported.exporter.eval_ended("eval-1", T0_NS + 5 * 10**9)
    assert exported.span("solvers").end_time == T0_NS + 5 * 10**9
    assert exported.span("inspect.sample").end_time == T0_NS + 5 * 10**9
    exported.exporter.sample_ended(UUID, None, T0_NS + 6 * 10**9)
    assert len(exported.finished_spans()) == 2


def test_mapped_event_types_produce_output(exported: Exported) -> None:
    send(exported, begin("tool", None, "bash", "tool", 1))
    events: dict[type[Event], Event] = {
        SpanBeginEvent: begin("other", None, "other", "solver", 1),
        SpanEndEvent: end("other", 2),
        ModelEvent: model_event("tool", 1),
        SandboxEvent: SandboxEvent(action="exec", cmd="ls", result=0, span_id="tool"),
        SampleLimitEvent: SampleLimitEvent(type="time", message="limit"),
        ToolEvent: ToolEvent(id="c", function="bash", arguments={}, span_id="tool"),
        ScoreEvent: ScoreEvent(score=Score(value="C")),
        ErrorEvent: ErrorEvent(
            error=EvalError(message="boom", traceback="", traceback_ansi="")
        ),
    }
    mapped = {t for t, h in _mapping._EVENT_HANDLING.items() if h != "skipped"}
    assert mapped == events.keys()
    for event in events.values():
        send(exported, event)
    send(exported, end("tool", 3))
    exported.exporter.sample_ended(UUID, None, T0_NS + 4 * 10**9)
    names = {s.name for s in exported.finished_spans()}
    assert {"other", "chat model", "execute_tool bash"} <= names
    tool_events = {e.name for e in exported.span("execute_tool bash").events}
    assert tool_events == {"inspect.sandbox.exec"}
    root = exported.span("inspect.sample")
    assert {e.name for e in root.events} == {"inspect.sample.limit", "exception"}
    assert {r.log_record.event_name for r in exported.records()} == {
        "inspect.sample.start",
        "inspect.span.start",
        "inspect.tool.call",
        "gen_ai.evaluation.result",
    }


def test_unhandled_event_type_warns_and_is_skipped(
    exported: Exported,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    handling = dict(_mapping._EVENT_HANDLING)
    handling.pop(SampleLimitEvent)
    monkeypatch.setattr(
        "inspect_ai._telemetry.otel._exporter._EVENT_HANDLING", handling
    )
    with caplog.at_level(logging.WARNING):
        send(exported, SampleLimitEvent(type="time", message="limit"))
    exported.exporter.sample_ended(UUID, None, T0_NS + 10**9)
    assert exported.span("inspect.sample").events == ()
    assert "skips SampleLimitEvent events" in caplog.text


def test_skipped_event_types_produce_nothing(exported: Exported) -> None:
    send(exported, InfoEvent(data="x"))
    exported.exporter.sample_ended(UUID, None, T0_NS + 10**9)
    assert [s.name for s in exported.finished_spans()] == ["inspect.sample"]
    assert exported.span("inspect.sample").events == ()
    assert [r.log_record.event_name for r in exported.records()] == [
        "inspect.sample.start"
    ]


@pytest.mark.parametrize(
    "value,expected",
    [("1", True), ("true", True), ("YES", True), ("0", False), ("", False)],
)
def test_otel_enabled_values(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv(OTEL_ENABLED_ENV, value)
    assert otel_enabled() is expected
    assert OTelHooks().enabled() is expected


def test_hooks_are_registered_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(otel_hooks, "_registered", False)
    monkeypatch.delenv(OTEL_ENABLED_ENV, raising=False)
    register_otel_hooks()
    assert not any(isinstance(h, OTelHooks) for h in get_all_hooks())


def _run_python(code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


EVAL_CODE = """
    import sys
    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    logs = eval(
        Task(dataset=[Sample(input="hi")]),
        model="mockllm/model",
        display="none",
        log_dir={log_dir!r},
    )
    assert logs[0].status == "success", logs[0].status
    print(sorted(m for m in sys.modules if m.startswith(("opentelemetry.sdk", "opentelemetry.exporter"))))
"""

# Makes `opentelemetry` look uninstalled. Packages that use it optionally, such
# as `acp`, catch the ImportError.
BLOCK_OTEL = """
    import importlib.abc, sys
    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name == "opentelemetry" or name.startswith("opentelemetry."):
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            return None
    sys.meta_path.insert(0, Block())
"""


def test_eval_without_the_switch_loads_no_otel_sdk(tmp_path: object) -> None:
    result = _run_python(
        EVAL_CODE.format(log_dir=str(tmp_path)), {OTEL_ENABLED_ENV: ""}
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[]"


def test_switch_without_the_extra_warns_once(tmp_path: object) -> None:
    code = (
        BLOCK_OTEL
        + EVAL_CODE.format(log_dir=str(tmp_path))
        + EVAL_CODE.format(log_dir=str(tmp_path))
    )
    result = _run_python(code, {OTEL_ENABLED_ENV: "1"})
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    assert output.count("INSPECT_OTEL_ENABLED is ignored") == 1
    assert "hooks enabled" not in output
