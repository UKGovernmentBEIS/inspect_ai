import base64
import hashlib
import json
import logging
import math
import os
import pathlib
from typing import Any, Literal

import pytest
from click.testing import CliRunner

from inspect_ai import Task, eval
from inspect_ai._cli.log import convert_command
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.content import ContentImage, ContentReasoning, ContentText
from inspect_ai._util.error import EvalError
from inspect_ai._util.file import filesystem
from inspect_ai.agent import as_tool, handoff, react
from inspect_ai.dataset import Sample
from inspect_ai.event import (
    CompactionEvent,
    Event,
    ModelEvent,
    SpanBeginEvent,
    SpanEndEvent,
    StepEvent,
    ToolEvent,
)
from inspect_ai.log import (
    EvalLog,
    convert_eval_logs,
    write_atif,
    write_eval_log,
)
from inspect_ai.log._formats import _atif_types as atif
from inspect_ai.log._formats.atif import atif_dir
from inspect_ai.log._log import (
    EvalConfig,
    EvalDataset,
    EvalSample,
    EvalSampleLimit,
    EvalSpec,
    EvalStatus,
)
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
    get_model,
)
from inspect_ai.model._openrouter_reasoning import (
    OPENROUTER_REASONING_DETAILS_SIGNATURE,
)
from inspect_ai.scorer import Score, includes
from inspect_ai.tool import ToolCall, ToolInfo, ToolParams, tool

SYSTEM = ChatMessageSystem(content="You are helpful.")
USER = ChatMessageUser(content="What is 1+2?")


def assistant(
    content: str | list[Any] = "", calls: list[tuple[str, str]] | None = None
) -> ChatMessageAssistant:
    return ChatMessageAssistant(
        content=content,
        tool_calls=[
            ToolCall(id=id, function=function, arguments={"x": 1})
            for id, function in calls or []
        ]
        or None,
        model="m",
    )


def model_event(
    input: list[ChatMessage],
    output: ChatMessageAssistant,
    span: str | None = None,
    **kwargs: Any,
) -> ModelEvent:
    return ModelEvent(
        model="mockllm/model",
        input=input,
        tools=kwargs.pop("tools", []),
        tool_choice="auto",
        config=kwargs.pop("config", GenerateConfig()),
        output=ModelOutput.from_message(output),
        span_id=span,
        **kwargs,
    )


def tool_event(
    id: str, result: Any = "ok", span: str | None = None, **kwargs: Any
) -> ToolEvent:
    return ToolEvent(
        id=id,
        function=kwargs.pop("function", "f"),
        arguments={},
        result=result,
        span_id=span,
        **kwargs,
    )


def span(
    id: str, name: str, type: str, events: list[Event], parent: str | None = None
) -> list[Event]:
    return [
        SpanBeginEvent(id=id, name=name, type=type, parent_id=parent, span_id=id),
        *events,
        SpanEndEvent(id=id, span_id=id),
    ]


def write_log(
    path: pathlib.Path,
    samples: list[EvalSample],
    status: EvalStatus = "success",
    solver: str | None = None,
) -> str:
    log = EvalLog(
        eval=EvalSpec(
            created="2026-01-01T00:00:00+00:00",
            task="task",
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
            solver=solver,
        ),
        status=status,
        samples=samples,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_eval_log(log, str(path))
    return str(path)


def sample(
    events: list[Event],
    uuid: str | None = "sampleuuid",
    messages: list[ChatMessage] | None = None,
    **kwargs: Any,
) -> EvalSample:
    return EvalSample(
        id=kwargs.pop("id", 1),
        epoch=kwargs.pop("epoch", 1),
        input="What is 1+2?",
        target="3",
        uuid=uuid,
        events=events,
        messages=messages or [],
        **kwargs,
    )


def convert(
    tmp_path: pathlib.Path, events: list[Event], **kwargs: Any
) -> dict[str, Any]:
    log = write_log(tmp_path / "logs" / "log.eval", [sample(events, **kwargs)])
    [path] = [p for p in write_atif(log, str(tmp_path / "out")) if p.endswith(".json")]
    return read_trajectory(path)


def read_trajectory(path: str) -> dict[str, Any]:
    def strict(value: str) -> Any:
        raise ValueError(f"non-strict JSON constant {value}")

    data = json.loads(pathlib.Path(path).read_text(), parse_constant=strict)
    atif.Trajectory.model_validate(data)
    return data


def results(step: dict[str, Any]) -> list[dict[str, Any]]:
    return step.get("observation", {}).get("results", [])


def test_atif_basic_trajectory(tmp_path: pathlib.Path) -> None:
    add = ToolInfo(name="f", description="first", parameters=ToolParams())
    add2 = ToolInfo(name="f", description="second", parameters=ToolParams())
    first = model_event(
        [SYSTEM, USER],
        assistant("calling", [("c1", "f"), ("c2", "f")]),
        tools=[add],
        config=GenerateConfig(reasoning_effort="high"),
    )
    events: list[Event] = [
        first,
        tool_event("c1", "one"),
        tool_event("c2", "two"),
        model_event([SYSTEM, USER], assistant("done"), tools=[add2]),
    ]
    first.output.usage = ModelUsage(
        input_tokens=10,
        output_tokens=5,
        total_tokens=20,
        input_tokens_cache_read=3,
        input_tokens_cache_write=2,
        total_cost=0.5,
    )
    trajectory = convert(
        tmp_path,
        events,
        scores={"s": Score(value=1), "nan": Score(value=math.nan)},
        error=EvalError(message="boom", traceback="", traceback_ansi=""),
        limit=EvalSampleLimit(type="message", limit=10),
    )

    assert trajectory["schema_version"] == "ATIF-v1.8"
    assert trajectory["session_id"] == trajectory["trajectory_id"] == "sampleuuid"
    assert trajectory["agent"]["name"] == "inspect_ai"
    assert trajectory["agent"]["model_name"] == "mockllm/model"
    # the last definition of a name wins
    assert trajectory["agent"]["tool_definitions"] == [
        {
            "type": "function",
            "function": {
                "name": "f",
                "description": "second",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }
    ]
    steps = trajectory["steps"]
    # system and user messages give a step the first time only
    assert [s["source"] for s in steps] == ["system", "user", "agent", "agent"]
    agent = steps[2]
    assert agent["message"] == "calling"
    assert agent["model_name"] == "mockllm/model"
    assert agent["reasoning_effort"] == "high"
    assert [c["tool_call_id"] for c in agent["tool_calls"]] == ["c1", "c2"]
    assert agent["metrics"] == {
        "prompt_tokens": 15,
        "completion_tokens": 5,
        "cached_tokens": 3,
        "cost_usd": 0.5,
    }
    # parallel calls: each result joins its own call
    assert [(r["source_call_id"], r["content"]) for r in results(agent)] == [
        ("c1", "one"),
        ("c2", "two"),
    ]
    assert trajectory["extra"] == {
        "sample_id": 1,
        "epoch": 1,
        "eval_id": trajectory["extra"]["eval_id"],
        "scores": {"s": 1, "nan": None},
        "error": "boom",
        "limit": {"type": "message", "limit": 10.0},
    }


def test_atif_bridged_result_follows_its_proposal(tmp_path: pathlib.Path) -> None:
    first = assistant("", [("c1", "f")])
    second = assistant("", [("c1", "f")])
    old = ChatMessageTool(content="first-result", tool_call_id="c1")
    new = ChatMessageTool(content="second-result", tool_call_id="c1")
    events: list[Event] = [
        model_event([SYSTEM, USER], first),
        model_event([SYSTEM, USER, first, old], second),
        model_event([SYSTEM, USER, first, old, second, new], assistant("done")),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [[r["content"] for r in results(step)] for step in steps[2:4]] == [
        ["first-result"],
        ["second-result"],
    ]


def test_atif_failed_call_keeps_input_steps(tmp_path: pathlib.Path) -> None:
    event = model_event([SYSTEM, USER], assistant("ignored"))
    event.output = ModelOutput(model="mockllm/model")
    trajectory = convert(tmp_path, [event])
    assert [step["source"] for step in trajectory["steps"]] == ["system", "user"]


def test_atif_failed_request_gives_no_agent_step(tmp_path: pathlib.Path) -> None:
    """A failed request records an empty assistant choice beside its error."""
    failed = model_event([SYSTEM, USER], assistant(""), error="ConnectionError()")
    retried = model_event([SYSTEM, USER], assistant("answer"))
    steps = convert(tmp_path, [failed, retried])["steps"]
    assert [(s["source"], s["message"]) for s in steps] == [
        ("system", "You are helpful."),
        ("user", "What is 1+2?"),
        ("agent", "answer"),
    ]


def test_atif_reads_a_file_uri_with_escapes(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(tmp_path / "logs" / "with space.eval", [sample(events)])
    [written] = write_atif(pathlib.Path(log).as_uri(), str(tmp_path / "out"))
    assert written == str(tmp_path / "out" / "with space" / "sampleuuid.json")


def test_atif_writes_under_a_url_root(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(tmp_path / "logs" / "log.eval", [sample(events)])
    for output_dir in ["memory://", "memory://pr-review/out/"]:
        [written] = write_atif(pathlib.Path(log).as_uri(), output_dir)
        assert written == f"{output_dir}log/sampleuuid.json"
        assert filesystem(written).exists(written)


def test_atif_result_joins_latest_proposing_step(tmp_path: pathlib.Path) -> None:
    a1 = assistant("", [("c1", "f")])
    a2 = assistant("", [("c1", "f")])
    events: list[Event] = [
        model_event([SYSTEM, USER], a1),
        tool_event("c1", "first"),
        model_event([SYSTEM, USER, a1], a2),
        tool_event("c1", "second"),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [r["content"] for r in results(steps[2])] == ["first"]
    assert [r["content"] for r in results(steps[3])] == ["second"]


def test_atif_results_join_the_proposing_message(tmp_path: pathlib.Path) -> None:
    """Two pending proposals share a call id (a provider can reuse one)."""
    a1 = assistant("", [("c1", "f")])
    a2 = assistant("", [("c1", "f")])
    a1.id, a2.id = "m1", "m2"
    events: list[Event] = [
        model_event([SYSTEM, USER], a1),
        model_event([SYSTEM, USER], a2),
        tool_event("c1", "first", call_message_id="m1"),
        tool_event("c1", "second", call_message_id="m2"),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [r["content"] for r in results(steps[2])] == ["first"]
    assert [r["content"] for r in results(steps[3])] == ["second"]


def test_atif_bridged_result_closes_every_call_with_its_id(
    tmp_path: pathlib.Path,
) -> None:
    """A result without its proposing message closes the other calls with its id."""
    a1 = assistant("", [("c1", "f")])
    a2 = assistant("", [("c1", "f")])
    a1.id, a2.id = "m1", "m2"
    reply = ChatMessageTool(content="result", tool_call_id="c1", function="f")
    events: list[Event] = [
        model_event([SYSTEM, USER], a1),
        model_event([SYSTEM, USER], a2),
        model_event([SYSTEM, USER, a2, reply], assistant("done")),
        model_event([SYSTEM, USER, a2, reply], assistant("again")),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [[r["content"] for r in results(step)] for step in steps[2:4]] == [
        [],
        ["result"],
    ]


def test_atif_agent_tool_call_ids_and_bridged_results(tmp_path: pathlib.Path) -> None:
    # the model reused one id; the bridge gave the agent new ids, and the
    # agent's own tools have no ToolEvent: their results are in the next input
    output = assistant("", [("dup", "f"), ("dup", "g")])
    later = assistant("next")
    events: list[Event] = [
        model_event([SYSTEM, USER], output, agent_tool_call_ids=["a1", "a2"]),
        tool_event("a2", "host tool"),
        model_event(
            [
                SYSTEM,
                USER,
                output,
                ChatMessageTool(content="own tool", tool_call_id="a1"),
                ChatMessageTool(content="host tool", tool_call_id="a2"),
            ],
            later,
        ),
        model_event([SYSTEM, USER], assistant("", [("b1", "f")])),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [c["tool_call_id"] for c in steps[2]["tool_calls"]] == ["a1", "a2"]
    assert [(r["source_call_id"], r["content"]) for r in results(steps[2])] == [
        ("a2", "host tool"),
        ("a1", "own tool"),
    ]
    # no later call has b1's result
    assert results(steps[4]) == []


def test_atif_utility_calls(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [
        model_event([SYSTEM, USER], assistant("turn", [("c1", "f")])),
        tool_event("c1"),
        model_event([SYSTEM, USER], assistant("bridged summary"), utility=True),
        model_event(
            [SYSTEM, USER], assistant("bridged tool", [("c2", "f")]), utility=True
        ),
        model_event(
            [ChatMessageSystem(content="Summarize."), USER],
            assistant("helper call"),
            origin="helper",
        ),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [s["message"] for s in steps if s["source"] == "agent"] == [
        "turn",
        "bridged tool",
    ]


def test_atif_scorer_calls_give_no_steps(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [
        *span(
            "solvers",
            "solvers",
            "solvers",
            [model_event([SYSTEM, USER], assistant("answer"), span="solvers")],
        ),
        *span(
            "scorers",
            "scorers",
            "scorers",
            [
                model_event(
                    [ChatMessageUser(content="grade it")],
                    assistant("GRADE: C"),
                    span="scorers",
                    origin="scorer",
                )
            ],
        ),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [s["message"] for s in steps] == [
        "You are helpful.",
        "What is 1+2?",
        "answer",
    ]


def test_atif_log_without_solvers_span(tmp_path: pathlib.Path) -> None:
    """A log before Inspect 0.3.100 has its solver and scorer spans at the top level."""
    events: list[Event] = [
        *span("init", "init", "init", []),
        *span(
            "generate",
            "generate",
            "solver",
            [model_event([SYSTEM, USER], assistant("answer"), span="generate")],
        ),
        *span(
            "grader",
            "model_graded_qa",
            "scorer",
            [
                model_event(
                    [ChatMessageUser(content="grade it")],
                    assistant("GRADE: C"),
                    span="grader",
                )
            ],
        ),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [s["message"] for s in steps] == [
        "You are helpful.",
        "What is 1+2?",
        "answer",
    ]


def test_atif_log_with_scorer_steps(tmp_path: pathlib.Path) -> None:
    """A log before span events (Inspect 0.3.90) brackets scoring with steps."""
    events: list[Event] = [
        StepEvent(action="begin", name="init"),
        StepEvent(action="end", name="init"),
        StepEvent(action="begin", type="solver", name="generate"),
        model_event([SYSTEM, USER], assistant("answer")),
        StepEvent(action="end", type="solver", name="generate"),
        StepEvent(action="begin", type="scorer", name="model_graded_qa"),
        model_event([ChatMessageUser(content="grade it")], assistant("GRADE: C")),
        StepEvent(action="end", type="scorer", name="model_graded_qa"),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [s["message"] for s in steps] == [
        "You are helpful.",
        "What is 1+2?",
        "answer",
    ]


def test_atif_real_log_without_solvers_span(tmp_path: pathlib.Path) -> None:
    """A browser agent's log from Inspect 0.3.95 keeps its turns and tool results."""
    log = (
        pathlib.Path(__file__).parents[1]
        / "analysis"
        / "test_logs"
        / "2025-05-12T20-27-36-04-00_browser.json"
    )
    [path] = write_atif(str(log), str(tmp_path))
    steps = read_trajectory(path)["steps"]
    agent = [s for s in steps if s["source"] == "agent"]
    calls = [c["tool_call_id"] for s in agent for c in s.get("tool_calls") or []]
    assert len(agent) == 5
    assert len(calls) == 4
    assert [r["source_call_id"] for s in agent for r in results(s)] == calls


def test_atif_as_tool_and_handoff_subagents(tmp_path: pathlib.Path) -> None:
    @tool
    def add() -> Any:
        async def execute(x: int, y: int) -> int:
            """Add.

            Args:
                x: x
                y: y
            """
            return x + y

        return execute

    def run(solver: Any, outputs: list[ModelOutput]) -> str:
        log = eval(
            Task(
                dataset=[Sample(input="1+2?", target="3")],
                solver=solver,
                scorer=includes(),
            ),
            model=get_model("mockllm/model", custom_outputs=outputs),
            log_dir=str(tmp_path / "logs"),
            display="none",
        )[0]
        [path] = write_atif(log.location, str(tmp_path / "out"))
        return path

    helper = react(name="helper", description="Helper", tools=[add()])
    call = ModelOutput.for_tool_call
    as_tool_path = run(
        react(tools=[as_tool(helper)]),
        [
            call("mockllm/model", "helper", {"input": "add"}),
            call("mockllm/model", "add", {"x": 1, "y": 2}),
            call("mockllm/model", "submit", {"answer": "3"}),
            call("mockllm/model", "submit", {"answer": "3"}),
        ],
    )
    handoff_path = run(
        react(tools=[handoff(helper)]),
        [
            call("mockllm/model", "transfer_to_helper", {}),
            call("mockllm/model", "submit", {"answer": "3"}),
            call("mockllm/model", "submit", {"answer": "3"}),
        ],
    )
    for path, function, content, referenced in [
        (as_tool_path, "helper", "3", True),
        (
            handoff_path,
            "transfer_to_helper",
            "Successfully transferred to helper.",
            False,
        ),
    ]:
        trajectory = read_trajectory(path)
        assert trajectory["agent"]["name"] == "react"
        [subagent] = trajectory["subagent_trajectories"]
        assert subagent["agent"]["name"] == "helper"
        step = next(
            s
            for s in trajectory["steps"]
            if any(c["function_name"] == function for c in s.get("tool_calls", []))
        )
        [result] = results(step)
        assert content in result["content"]
        assert result.get("subagent_trajectory_ref") == (
            [{"trajectory_id": subagent["trajectory_id"]}] if referenced else None
        )


def test_atif_agent_span_no_tool_started(tmp_path: pathlib.Path) -> None:
    inner_user = ChatMessageUser(content="inner task")
    events: list[Event] = [
        model_event([SYSTEM, USER], assistant("outer")),
        *span(
            "inner",
            "inner",
            "agent",
            [
                model_event([SYSTEM, inner_user], assistant("inner one"), span="inner"),
                model_event([SYSTEM, inner_user], assistant("inner two"), span="inner"),
            ],
        ),
    ]
    trajectory = convert(tmp_path, events)
    [subagent] = trajectory["subagent_trajectories"]
    assert subagent["trajectory_id"] == "inner"
    assert subagent["agent"]["name"] == "inner"
    dispatch = trajectory["steps"][-1]
    assert dispatch["source"] == "agent"
    assert dispatch["llm_call_count"] == 0
    assert results(dispatch) == [
        {"subagent_trajectory_ref": [{"trajectory_id": "inner"}]}
    ]


@pytest.mark.parametrize(
    "compaction_type,later,expected",
    [
        ("summary", True, {"type": "compaction", "boundary": "replace"}),
        ("trim", True, {"type": "pruning", "boundary": "truncate"}),
        ("edit", True, {"type": "pruning"}),
        ("summary", False, {"type": "compaction"}),
    ],
)
def test_atif_compaction(
    tmp_path: pathlib.Path,
    compaction_type: Literal["summary", "edit", "trim"],
    later: bool,
    expected: dict[str, str],
) -> None:
    summary = ChatMessageUser(content="Summary of earlier work.")
    events: list[Event] = [
        model_event([SYSTEM, USER], assistant("first")),
        model_event(
            [SYSTEM, USER, ChatMessageUser(content="summarize")],
            assistant("Summary of earlier work."),
            origin="compaction",
        ),
        CompactionEvent(type=compaction_type),
    ]
    if later:
        events.append(model_event([SYSTEM, summary], assistant("second")))
    steps = convert(tmp_path, events)["steps"]
    compaction = next(s for s in steps if s["source"] == "system" and "extra" in s)
    assert compaction["message"] == f"Context {compaction_type} compaction"
    assert compaction["extra"] == {"context_management": expected}
    if expected.get("boundary") == "replace":
        assert results(compaction) == [
            {"content": "You are helpful.", "extra": {"role": "system"}},
            {"content": "Summary of earlier work.", "extra": {"role": "user"}},
        ]
        # those messages give no other step
        assert "Summary of earlier work." not in [
            s["message"] for s in steps if s["source"] == "user"
        ]
    else:
        assert "observation" not in compaction
    assert [s["message"] for s in steps if s["source"] == "agent"] == (
        ["first", "second"] if later else ["first"]
    )


def test_atif_failed_compaction_gives_no_step(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [
        model_event([SYSTEM, USER], assistant("first")),
        CompactionEvent(type="summary", metadata={"error": "failed"}),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [s["source"] for s in steps] == ["system", "user", "agent"]


@pytest.mark.parametrize(
    "blocks,expected",
    [
        ([ContentReasoning(reasoning="plain")], "plain"),
        (
            [
                ContentReasoning(
                    reasoning="signature", summary="readable", redacted=True
                )
            ],
            "readable",
        ),
        ([ContentReasoning(reasoning="encrypted", redacted=True)], None),
        (
            [
                ContentReasoning(reasoning="a"),
                ContentReasoning(reasoning="", summary="b"),
            ],
            "a\n\nb",
        ),
        (
            [
                ContentReasoning(
                    reasoning='[{"type": "x"}]',
                    signature=f'{OPENROUTER_REASONING_DETAILS_SIGNATURE}[{{"type": "x"}}]',
                )
            ],
            None,
        ),
    ],
)
def test_atif_reasoning(
    tmp_path: pathlib.Path, blocks: list[ContentReasoning], expected: str | None
) -> None:
    output = assistant([*blocks, ContentText(text="answer")])
    steps = convert(tmp_path, [model_event([SYSTEM, USER], output)])["steps"]
    assert steps[2]["message"] == "answer"
    assert steps[2].get("reasoning_content") == expected


PNG_BYTES = b"\x89PNG fake image"
PNG = base64.b64encode(PNG_BYTES).decode()


def test_atif_images(tmp_path: pathlib.Path) -> None:
    user = ChatMessageUser(
        content=[
            ContentText(text="look"),
            ContentImage(image=f"data:image/png;base64,{PNG}"),
            ContentImage(image="https://example.com/cat.JPG#frame"),
            ContentImage(image="/local/path.png"),
            ContentImage(image="data:image/bmp;base64,AAAA"),
        ]
    )
    events: list[Event] = [model_event([SYSTEM, user], assistant("seen"))]
    log = write_log(
        tmp_path / "logs" / "log.eval",
        [sample(events, uuid="u1"), sample(events, uuid="u2", id=2)],
    )
    written = write_atif(log, str(tmp_path / "out"))
    image_name = f"images/{hashlib.sha256(PNG_BYTES).hexdigest()}.png"
    # the image is written once for both samples
    assert [p for p in written if "images/" in p] == [
        str(tmp_path / "out" / "log" / image_name)
    ]
    trajectory = read_trajectory(str(tmp_path / "out" / "log" / "u1.json"))
    assert trajectory["steps"][1]["message"] == [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"media_type": "image/png", "path": image_name}},
        {
            "type": "image",
            "source": {
                "media_type": "image/jpeg",
                "path": "https://example.com/cat.JPG#frame",
            },
        },
    ]


def test_atif_sample_with_no_step(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    messages: list[ChatMessage] = [SYSTEM, USER, assistant("3")]
    log = write_log(tmp_path / "logs" / "log.eval", [sample([], messages=messages)])
    with caplog.at_level(logging.WARNING):
        assert write_atif(log, str(tmp_path / "out")) == []
    assert "no ATIF step" in caplog.text


@pytest.mark.parametrize(
    "uuid,match",
    [
        (None, "no uuid"),
        ("has/slash", "cannot be used"),
        ("valid\n", "cannot be used"),
    ],
)
def test_atif_unusable_uuid_raises(
    tmp_path: pathlib.Path, uuid: str | None, match: str
) -> None:
    log = write_log(
        tmp_path / "logs" / "log.json",
        [sample([model_event([SYSTEM, USER], assistant("a"))], uuid=uuid)],
    )
    with pytest.raises(ValueError, match=match):
        write_atif(log, str(tmp_path / "out"))


@pytest.mark.parametrize("status", ["success", "error", "cancelled"])
def test_atif_converts_status(tmp_path: pathlib.Path, status: EvalStatus) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(tmp_path / "logs" / "log.eval", [sample(events)], status=status)
    assert len(write_atif(log, str(tmp_path / "out"))) == 1


def test_atif_refuses_started_log(tmp_path: pathlib.Path) -> None:
    log = write_log(tmp_path / "logs" / "log.json", [], status="started")
    with pytest.raises(ValueError, match="status 'started'"):
        write_atif(log, str(tmp_path / "out"))


def test_atif_directory_skips_unsupported_log_with_bad_samples(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    started = tmp_path / "logs" / "2026-01-01T00-00-00_task_started.json"
    write_log(started, [sample(events)], status="started")
    data = json.loads(started.read_text())
    data["samples"] = [{"id": 1}]
    started.write_text(json.dumps(data))
    write_log(tmp_path / "logs" / "good.eval", [sample(events)])
    with caplog.at_level(logging.WARNING):
        convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert str(started) in caplog.text
    assert (tmp_path / "out" / "good" / "sampleuuid.json").exists()


def test_atif_directory_conversion_keeps_percent_in_file_names(
    tmp_path: pathlib.Path,
) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    write_log(tmp_path / "logs" / "a%20b.eval", [sample(events)])
    convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert (tmp_path / "out" / "a%20b" / "sampleuuid.json").exists()


def test_atif_directory_conversion(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    write_log(tmp_path / "logs" / "a.eval", [sample(events)])
    write_log(tmp_path / "logs" / "nested" / "b.eval", [sample(events)])
    started = write_log(tmp_path / "logs" / "c.eval", [], status="started")
    with caplog.at_level(logging.WARNING):
        convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert started in caplog.text
    assert sorted(
        p.relative_to(tmp_path / "out").as_posix()
        for p in (tmp_path / "out").rglob("*.json")
    ) == ["a/sampleuuid.json", "b/sampleuuid.json"]


def test_atif_directory_conversion_refuses_logs_sharing_a_directory(
    tmp_path: pathlib.Path,
) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    first = write_log(tmp_path / "logs" / "x" / "a.eval", [sample(events, uuid="u1")])
    second = write_log(tmp_path / "logs" / "y" / "a.eval", [sample(events, uuid="u2")])
    with pytest.raises(ValueError) as raised:
        convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert first in str(raised.value) and second in str(raised.value)
    assert not (tmp_path / "out").exists()


def test_atif_directory_conversion_ignores_unconvertible_logs_sharing_a_directory(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    write_log(tmp_path / "logs" / "x" / "a.eval", [sample(events, uuid="u1")])
    started = write_log(
        tmp_path / "logs" / "y" / "a.eval", [sample(events, uuid="u2")], "started"
    )
    with caplog.at_level(logging.WARNING):
        convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert started in caplog.text
    assert sorted(
        p.relative_to(tmp_path / "out").as_posix()
        for p in (tmp_path / "out").rglob("*.json")
    ) == ["a/u1.json"]


def test_atif_refuses_a_log_stem_with_a_drive(tmp_path: pathlib.Path) -> None:
    """Windows joins a drive-qualified stem (`C:x`) outside the output directory."""
    with pytest.raises(ValueError, match="drive"):
        atif_dir("s3://bucket/logs/C:x.eval", str(tmp_path / "out"))


def test_atif_directory_conversion_refuses_stems_differing_only_by_case(
    tmp_path: pathlib.Path,
) -> None:
    """A case-insensitive volume (macOS, Windows) makes them one directory."""
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    first = write_log(tmp_path / "logs" / "x" / "Run.eval", [sample(events, uuid="u1")])
    second = write_log(
        tmp_path / "logs" / "y" / "run.eval", [sample(events, uuid="u2")]
    )
    with pytest.raises(ValueError) as raised:
        convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert first in str(raised.value) and second in str(raised.value)
    assert not (tmp_path / "out").exists()


def test_atif_directory_conversion_hides_merged_shards(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    covered = write_log(
        tmp_path / "logs" / "a.shards" / "0" / "covered.eval", [sample(events)]
    )
    os.utime(covered, (0, 0))
    write_log(tmp_path / "logs" / "a.eval", [sample(events)])
    write_log(
        tmp_path / "logs" / "b.shards" / "0" / "standalone.eval", [sample(events)]
    )
    convert_eval_logs(str(tmp_path / "logs"), "atif", str(tmp_path / "out"))
    assert sorted(
        p.relative_to(tmp_path / "out").as_posix()
        for p in (tmp_path / "out").rglob("*.json")
    ) == ["a/sampleuuid.json", "standalone/sampleuuid.json"]


def test_atif_overwrite(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(tmp_path / "logs" / "log.eval", [sample(events)])
    out = str(tmp_path / "out")
    first = write_atif(log, out)
    with pytest.raises(FileExistsError):
        write_atif(log, out)
    assert write_atif(log, out, overwrite=True) == first


def test_atif_concurrent_conversion_conflicts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(tmp_path / "logs" / "log.eval", [sample(events)])
    out = str(tmp_path / "out")
    [path] = write_atif(log, out)
    pathlib.Path(path).write_text("written by another conversion")

    async def absent(self: AsyncFilesystem, filename: str) -> bool:
        return False

    monkeypatch.setattr(AsyncFilesystem, "exists", absent)
    with pytest.raises(FileExistsError, match="already exists"):
        write_atif(log, out)
    assert pathlib.Path(path).read_text() == "written by another conversion"


def test_atif_agent_name(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(
        tmp_path / "logs" / "log.eval", [sample(events)], solver="pkg/my_agent"
    )
    [path] = write_atif(log, str(tmp_path / "out"))
    assert read_trajectory(path)["agent"]["name"] == "my_agent"


def test_atif_cli(tmp_path: pathlib.Path) -> None:
    events: list[Event] = [model_event([SYSTEM, USER], assistant("a"))]
    log = write_log(tmp_path / "logs" / "log.eval", [sample(events)])
    result = CliRunner().invoke(
        convert_command, [log, "--to", "atif", "--output-dir", str(tmp_path / "out")]
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "out" / "log" / "sampleuuid.json").exists()
