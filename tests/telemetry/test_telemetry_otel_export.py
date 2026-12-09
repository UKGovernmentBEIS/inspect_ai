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

from inspect_ai import Task, eval_async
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
from inspect_ai._telemetry.otel._mapping import (
    SampleIds,
    SpanInfo,
    nearest_agent_span_id,
)
from inspect_ai._util.error import EvalError
from inspect_ai._util.registry import RegistryInfo, set_registry_info
from inspect_ai.agent import handoff, react
from inspect_ai.dataset import Sample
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
from inspect_ai.hooks import _hooks as hooks_module
from inspect_ai.hooks._hooks import get_all_hooks
from inspect_ai.log import EvalSample
from inspect_ai.model import GenerateConfig, Model, ModelOutput, get_model
from inspect_ai.scorer import Score, includes
from inspect_ai.tool import Tool, bash, tool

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


def test_resource_has_the_service_name_and_the_harness_emitter(
    exported: Exported,
) -> None:
    exported.exporter.sample_ended(UUID, None, T0_NS + 10**9)
    root = exported.span("inspect.sample")
    assert root.resource.attributes["service.name"] == "inspect_ai"
    assert root.resource.attributes["inspect.emitter"] == "harness"
    (record,) = exported.records("inspect.sample.start")
    assert record.resource.attributes["inspect.emitter"] == "harness"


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
        Task(dataset=[Sample(input="hi")], **({{"solver": SOLVER}} if "SOLVER" in globals() else {{}})),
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


# Prints when a sample starts, so a test can check that none did.
STARTED_SOLVER = """
    from inspect_ai.solver import solver
    @solver
    def started():
        async def solve(state, generate):
            print("sample started")
            return state
        return solve
    SOLVER = started()
"""


def test_eval_without_the_switch_loads_no_otel_sdk(tmp_path: object) -> None:
    result = _run_python(
        EVAL_CODE.format(log_dir=str(tmp_path)), {OTEL_ENABLED_ENV: ""}
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[]"


def test_switch_without_the_extra_stops_the_eval(tmp_path: object) -> None:
    code = BLOCK_OTEL + STARTED_SOLVER + EVAL_CODE.format(log_dir=str(tmp_path))
    result = _run_python(code, {OTEL_ENABLED_ENV: "1"})
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert (
        "INSPECT_OTEL_ENABLED is set, but the OTel exporter isn't installed" in output
    )
    assert "sample started" not in output


def test_switch_without_the_extra_doesnt_stop_a_model_outside_an_eval() -> None:
    code = (
        BLOCK_OTEL
        + """
    from inspect_ai.model import get_model
    get_model("mockllm/model")
    print("model ready")
    """
    )
    result = _run_python(code, {OTEL_ENABLED_ENV: "1"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "model ready"


# End to end: mockllm tasks run with the hooks and in-memory exporters.


@tool
def lookup() -> Tool:
    async def execute(query: str) -> str:
        """Look up a fact.

        Args:
          query: What to look up.
        """
        return "Paris"

    return execute


@pytest.fixture
def otel_eval(monkeypatch: pytest.MonkeyPatch) -> Exported:
    spans = InMemorySpanExporter()
    logs = InMemoryLogRecordExporter()
    exporter = SampleTraceExporter(
        SimpleSpanProcessor(spans), SimpleLogRecordProcessor(logs)
    )
    hook = OTelHooks(exporter)
    set_registry_info(
        hook, RegistryInfo(type="hooks", name="otel_test", metadata={"description": ""})
    )
    monkeypatch.setenv(OTEL_ENABLED_ENV, "1")
    # Keeps init_hooks() from registering a second, OTLP-backed instance.
    monkeypatch.setattr(otel_hooks, "_registered", True)
    monkeypatch.setattr(hooks_module, "get_all_hooks", lambda: [hook])
    return Exported(exporter, spans, logs)


def handoff_task() -> Task:
    researcher = react(
        name="researcher", description="Looks things up", tools=[lookup()]
    )
    supervisor = react(name="supervisor", tools=[handoff(researcher)])
    return Task(
        dataset=[Sample(id="france", input="Capital of France?", target="Paris")],
        solver=supervisor,
        scorer=includes(),
        epochs=2,
    )


def handoff_model() -> Model:
    one_run = [
        ModelOutput.for_tool_call("mockllm/model", "transfer_to_researcher", {}),
        ModelOutput.for_tool_call("mockllm/model", "lookup", {"query": "France"}),
        ModelOutput.for_tool_call("mockllm/model", "submit", {"answer": "Paris"}),
        ModelOutput.for_tool_call("mockllm/model", "submit", {"answer": "Paris"}),
    ]
    return get_model("mockllm/model", custom_outputs=one_run * 2)


def sandbox_task() -> Task:
    return Task(
        dataset=[Sample(input="Say hi", target="hi")],
        solver=react(tools=[bash()]),
        scorer=includes(),
        sandbox="local",
    )


def sandbox_model() -> Model:
    return get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call("mockllm/model", "bash", {"command": "echo hi"}),
            ModelOutput.for_tool_call("mockllm/model", "submit", {"answer": "hi"}),
        ],
    )


def check_trace(exported: Exported, sample: EvalSample) -> list[ReadableSpan]:
    """Check a sample run's trace against its transcript; return its spans."""
    uuid = sample.uuid
    assert uuid is not None
    trace_id = int(otel_trace_id(uuid), 16)
    spans = [s for s in exported.finished_spans() if s.context.trace_id == trace_id]
    begins = [e for e in sample.events if isinstance(e, SpanBeginEvent)]
    tree = {e.id: SpanInfo(e.id, e.parent_id, e.name, e.type) for e in begins}

    def otel_id(inspect_id: str) -> int:
        return int(otel_span_id(uuid, inspect_id), 16)

    (root,) = [s for s in spans if s.name == "inspect.sample"]
    assert root.parent is None
    assert (root.attributes or {})["inspect.epoch"] == sample.epoch
    by_inspect_id = {
        str((s.attributes or {})["inspect.span.id"]): s
        for s in spans
        if s.attributes and "inspect.span.id" in s.attributes
    }
    # The init span and its children are recorded before hooks receive events.
    missing = {id for id in tree if id not in by_inspect_id}
    assert {tree[id].type for id in missing} <= {"init"}
    for id, span in by_inspect_id.items():
        info = tree[id]
        assert span.context.span_id == otel_id(id)
        assert span.parent is not None
        if info.parent_id in by_inspect_id:
            assert span.parent.span_id == otel_id(info.parent_id)
        else:
            assert span.parent.span_id == root.context.span_id

    models = [e for e in sample.events if isinstance(e, ModelEvent)]
    model_spans = [s for s in spans if s.name == "chat model"]
    assert len(model_spans) == len(models)
    assert sorted(s.parent.span_id for s in model_spans if s.parent) == sorted(
        otel_id(e.span_id) for e in models if e.span_id
    )

    for span in spans:
        attributes = span.attributes or {}
        assert attributes["inspect.sample.uuid"] == uuid
        own_id = attributes.get("inspect.span.id")
        parent_id = None
        if span.parent is not None:
            parent_id = next(
                (
                    i
                    for i, s in by_inspect_id.items()
                    if s.context.span_id == span.parent.span_id
                ),
                None,
            )
        start_from = own_id if isinstance(own_id, str) else parent_id
        assert attributes.get("inspect.agent.span_id") == nearest_agent_span_id(
            start_from, tree
        )

    starts = [
        r.log_record
        for r in exported.records("inspect.span.start")
        if r.log_record.trace_id == trace_id
    ]
    assert sorted(r.span_id or 0 for r in starts) == sorted(
        otel_id(id) for id in by_inspect_id
    )
    return spans


async def test_handoff_traces(otel_eval: Exported) -> None:
    (log,) = await eval_async(
        handoff_task(),
        model=handoff_model(),
        max_samples=1,
    )
    assert log.status == "success"
    assert log.samples is not None and len(log.samples) == 2
    researchers: list[str] = []
    for sample in log.samples:
        spans = check_trace(otel_eval, sample)
        names = [s.name for s in spans]
        for name in [
            "solvers",
            "react",
            "invoke_agent supervisor",
            "researcher",
            "execute_tool transfer_to_researcher",
            "invoke_agent researcher",
            "execute_tool lookup",
            "scorers",
            "includes",
        ]:
            assert name in names
        (researcher,) = [s for s in spans if s.name == "invoke_agent researcher"]
        attributes = researcher.attributes or {}
        assert attributes["gen_ai.agent.name"] == "researcher"
        assert attributes["inspect.agent.span_id"] == attributes["inspect.span.id"]
        researchers.append(str(attributes["inspect.agent.span_id"]))
    assert len(set(researchers)) == 2

    tool_calls = otel_eval.records("inspect.tool.call")
    assert sorted(
        str((r.log_record.attributes or {})["gen_ai.tool.name"]) for r in tool_calls
    ) == sorted(["transfer_to_researcher", "lookup", "submit", "submit"] * 2)
    assert len(otel_eval.records("gen_ai.evaluation.result")) == 2
    assert len(otel_eval.records("inspect.sample.start")) == 2


async def test_sandbox_exec_and_score_traces(otel_eval: Exported) -> None:
    (log,) = await eval_async(sandbox_task(), model=sandbox_model())
    assert log.status == "success"
    assert log.samples is not None
    (sample,) = log.samples
    spans = check_trace(otel_eval, sample)
    (bash_span,) = [s for s in spans if s.name == "execute_tool bash"]
    execs = [e for e in bash_span.events if e.name == "inspect.sandbox.exec"]
    assert len(execs) == 1
    assert (execs[0].attributes or {})["process.exit.code"] == 0
    (score,) = otel_eval.records("gen_ai.evaluation.result")
    assert (score.log_record.attributes or {})["gen_ai.evaluation.name"] == "includes"
