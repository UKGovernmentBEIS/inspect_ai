import base64
import hashlib
import json
import logging
import math
import ntpath
import os
import pathlib
from typing import Any, Literal

import pytest
from click.testing import CliRunner

from inspect_ai import Task, eval
from inspect_ai._cli.log import convert_command
from inspect_ai._util.content import (
    Content,
    ContentImage,
    ContentReasoning,
    ContentText,
)
from inspect_ai._util.error import EvalError
from inspect_ai._util.file import filesystem
from inspect_ai.agent import (
    Agent,
    AgentState,
    agent,
    as_solver,
    as_tool,
    deepagent,
    general,
    handoff,
    react,
    run,
)
from inspect_ai.dataset import Sample
from inspect_ai.event import (
    CompactionEvent,
    Event,
    ModelEvent,
    SpanBeginEvent,
    SpanEndEvent,
    StepEvent,
    ToolEvent,
    timeline_branch,
)
from inspect_ai.log import (
    EvalLog,
    convert_eval_logs,
    write_atif,
    write_eval_log,
)
from inspect_ai.log._formats import _atif_types as atif
from inspect_ai.log._formats import atif as atif_module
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
    ModelFallback,
    ModelOutput,
    ModelUsage,
    get_model,
)
from inspect_ai.model._model import (
    collapse_consecutive_user_messages,
    tool_result_media_as_user_message,
)
from inspect_ai.model._openrouter_reasoning import (
    OPENROUTER_REASONING_DETAILS_SIGNATURE,
)
from inspect_ai.scorer import Score, includes, model_graded_qa
from inspect_ai.solver import (
    Generate,
    Solver,
    TaskState,
    generate,
    solver,
    use_tools,
)
from inspect_ai.tool import ToolCall, ToolCallError, ToolInfo, ToolParams, tool
from inspect_ai.util import SandboxTimeoutError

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


def test_atif_cache_read_has_no_cost(tmp_path: pathlib.Path) -> None:
    """Inspect's cache returns the stored output without a provider call."""
    events: list[Event] = []
    for cache in (None, "read"):
        event = model_event([SYSTEM, USER], assistant("a"), cache=cache)
        event.output.usage = ModelUsage(
            input_tokens=10,
            output_tokens=5,
            total_tokens=18,
            input_tokens_cache_read=3,
            total_cost=0.015,
        )
        events.append(event)
    steps = convert(tmp_path, events)["steps"]
    billed, cached = [s["metrics"] for s in steps if s["source"] == "agent"]
    # a billed call with cached prompt tokens keeps its cost
    assert billed["cost_usd"] == 0.015 and billed["cached_tokens"] == 3
    assert "cost_usd" not in cached


def test_atif_bridged_tool_error_gives_its_message(tmp_path: pathlib.Path) -> None:
    call = assistant("", [("c1", "f")])
    reply = ChatMessageTool(
        content="",
        tool_call_id="c1",
        function="f",
        error=ToolCallError("unknown", "File not found"),
    )
    events: list[Event] = [
        model_event([SYSTEM, USER], call),
        model_event([SYSTEM, USER, call, reply], assistant("done")),
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [r["content"] for r in results(steps[2])] == ["File not found"]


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


@agent
def critic() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        state.messages.append(ChatMessageUser(content="Critique it."))
        state.output = await get_model().generate(state.messages)
        state.messages.append(state.output.message)
        return state

    return execute


def run_trajectory(
    tmp_path: pathlib.Path,
    solver: Any,
    outputs: list[str],
    input: str = "1+2?",
    scorer: Any = None,
) -> dict[str, Any] | None:
    log = eval(
        Task(dataset=[Sample(input=input, target="4")], solver=solver, scorer=scorer),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.from_content("mockllm/model", o) for o in outputs
            ],
        ),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    paths = write_atif(log.location, str(tmp_path / "out"))
    return read_trajectory(paths[0]) if paths else None


def agent_turns(trajectory: dict[str, Any]) -> list[str]:
    """The main agent's turns: each message, or "subagent" for a dispatch."""
    return [
        "subagent"
        if any("subagent_trajectory_ref" in r for r in results(s))
        else s["message"]
        for s in trajectory["steps"]
        if s["source"] == "agent"
    ]


@pytest.mark.parametrize(
    "solver,outputs,turns",
    [
        (
            [generate(), as_solver(critic()), generate()],
            ["draft", "critique", "revision"],
            ["draft", "critique", "revision"],
        ),
        (
            [
                generate(),
                as_solver(critic()),
                generate(),
                as_solver(critic()),
                generate(),
            ],
            ["draft", "critique", "revision", "critique 2", "revision 2"],
            ["draft", "subagent", "revision", "subagent", "revision 2"],
        ),
    ],
    ids=["one-agent", "two-agents"],
)
def test_atif_keeps_transcript_order_of_solvers_and_agents(
    tmp_path: pathlib.Path, solver: list[Any], outputs: list[str], turns: list[str]
) -> None:
    trajectory = run_trajectory(tmp_path, solver, outputs)
    assert trajectory is not None
    assert agent_turns(trajectory) == turns
    times = [s["timestamp"] for s in trajectory["steps"] if "timestamp" in s]
    assert times == sorted(times)


def test_atif_keeps_a_solver_s_own_turns_around_an_agent(
    tmp_path: pathlib.Path,
) -> None:
    @solver
    def revise() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            state = await generate(state)
            critiqued = await run(critic(), state.messages)
            state.messages = list(critiqued.messages)
            return await generate(state)

        return solve

    trajectory = run_trajectory(tmp_path, revise(), ["draft", "critique", "revision"])
    assert trajectory is not None
    assert agent_turns(trajectory) == ["draft", "critique", "revision"]


def test_atif_drops_a_cache_warmup_around_an_agent(tmp_path: pathlib.Path) -> None:
    @solver
    def warm_then_critique() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await get_model().generate("Hi", config=GenerateConfig(max_tokens=1))
            state = await generate(state)
            critiqued = await run(critic(), state.messages)
            state.messages = list(critiqued.messages)
            return state

        return solve

    trajectory = run_trajectory(
        tmp_path, warm_then_critique(), ["ok", "draft", "critique"]
    )
    assert trajectory is not None
    assert agent_turns(trajectory) == ["draft", "critique"]
    assert "Hi" not in [s["message"] for s in trajectory["steps"]]


def test_atif_keeps_a_one_token_answer_but_not_a_cache_warmup(
    tmp_path: pathlib.Path,
) -> None:
    @solver
    def answer_then_explain() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            state = await generate(state, max_tokens=1)
            state.messages.append(ChatMessageUser(content="Explain."))
            return await generate(state)

        return solve

    @solver
    def warm_then_answer() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await get_model().generate("Hi", config=GenerateConfig(max_tokens=1))
            return await generate(state)

        return solve

    trajectory = run_trajectory(
        tmp_path / "answer", answer_then_explain(), ["4", "Because."], "2+2?"
    )
    assert trajectory is not None
    assert agent_turns(trajectory) == ["4", "Because."]
    trajectory = run_trajectory(
        tmp_path / "single", generate(max_tokens=1), ["4"], "2+2?"
    )
    assert trajectory is not None
    assert agent_turns(trajectory) == ["4"]
    trajectory = run_trajectory(
        tmp_path / "warmup", warm_then_answer(), ["ok", "4"], "2+2?"
    )
    assert trajectory is not None
    assert agent_turns(trajectory) == ["4"]


@pytest.mark.parametrize("critic_at", [None, "after", "in-branch"])
def test_atif_leaves_a_branch_out_of_the_conversation(
    tmp_path: pathlib.Path, critic_at: str | None
) -> None:
    @solver
    def try_another_way() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            state = await generate(state)
            async with timeline_branch(
                name="alternative", from_anchor=state.messages[-1].id or ""
            ):
                await get_model().generate(
                    [*state.messages, ChatMessageUser(content="Try another way.")]
                )
                if critic_at == "in-branch":
                    await run(critic(), state.messages)
            if critic_at == "after":
                critiqued = await run(critic(), state.messages)
                state.messages = list(critiqued.messages)
            return await generate(state)

        return solve

    outputs = ["draft", "alternative", *(["critique"] if critic_at else []), "final"]
    trajectory = run_trajectory(tmp_path, try_another_way(), outputs)
    assert trajectory is not None
    turns = {
        None: ["draft", "final"],
        # one agent: the timeline makes the critic the root
        "after": ["draft", "critique", "final"],
        "in-branch": ["draft", "subagent", "final"],
    }[critic_at]
    assert agent_turns(trajectory) == turns
    assert "Try another way." not in [s["message"] for s in trajectory["steps"]]
    if critic_at == "in-branch":
        [subagent] = trajectory["subagent_trajectories"]
        assert agent_turns(subagent) == ["critique"]


@pytest.mark.parametrize("other_call", ["grader", "warmup"])
def test_atif_keeps_an_answer_made_in_a_branch(
    tmp_path: pathlib.Path, other_call: str
) -> None:
    @solver
    def answer_in_a_branch() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if other_call == "warmup":
                await get_model().generate("Hi", config=GenerateConfig(max_tokens=1))
            async with timeline_branch(name="answer", from_anchor=""):
                return await generate(state)

        return solve

    grader = other_call == "grader"
    trajectory = run_trajectory(
        tmp_path,
        answer_in_a_branch(),
        ["4", "GRADE: C"] if grader else ["ok", "4"],
        "2+2?",
        scorer=model_graded_qa() if grader else None,
    )
    assert trajectory is not None
    assert agent_turns(trajectory) == ["4"]


def test_atif_keeps_a_fallback_answer_made_in_a_branch(
    tmp_path: pathlib.Path,
) -> None:
    """A failed call gives no answer, so a branch that retries it is the conversation."""
    calls = 0

    def fail_then_answer(*_: Any) -> ModelOutput:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("model unavailable")
        return ModelOutput.from_content("mockllm/model", "4")

    @solver
    def retry_in_a_branch() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            try:
                return await generate(state)
            except RuntimeError:
                async with timeline_branch(name="fallback", from_anchor=""):
                    return await generate(state)

        return solve

    log = eval(
        Task(dataset=[Sample(input="2+2?", target="4")], solver=retry_in_a_branch()),
        model=get_model("mockllm/model", custom_outputs=fail_then_answer),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    assert log.status == "success"
    assert log.samples and log.samples[0].output.completion == "4"
    [path] = write_atif(log.location, str(tmp_path / "out"))
    assert agent_turns(read_trajectory(path)) == ["4"]


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("fork", [False, True])
def test_atif_references_a_deepagent_subagent_once(
    tmp_path: pathlib.Path, fork: bool, background: bool
) -> None:
    call = ModelOutput.for_tool_call
    # the worker has its own model, so a background worker's calls cannot
    # take the parent's outputs
    worker = get_model(
        "mockllm/worker",
        custom_outputs=[call("mockllm/worker", "submit", {"answer": "sub"})],
    )
    log = eval(
        Task(
            dataset=[Sample(input="Do the task")],
            solver=deepagent(
                subagents=[general(fork=fork, model=worker)],
                submit=True,
                memory=False,
                todo_write=False,
                background=background,
            ),
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                call("mockllm/model", "agent", {"prompt": "Do it.", "background": True})
                if background
                else call("mockllm/model", "agent", {"prompt": "Do it."}),
                *(
                    [call("mockllm/model", "agent_wait", {"agent_ids": ["AGENT-1"]})]
                    if background
                    else []
                ),
                call("mockllm/model", "submit", {"answer": "done"}),
            ],
        ),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    [path] = write_atif(log.location, str(tmp_path / "out"))
    trajectory = read_trajectory(path)
    [subagent] = trajectory.get("subagent_trajectories") or [None]
    assert subagent is not None
    assert agent_turns(subagent) == ["tool call for tool submit"]
    references = [
        ([c["function_name"] for c in step.get("tool_calls", [])], result["content"])
        for step in trajectory["steps"]
        for result in results(step)
        if result.get("subagent_trajectory_ref")
        == [{"trajectory_id": subagent["trajectory_id"]}]
    ]
    assert references == [(["agent"], "Dispatched AGENT-1." if background else "sub")]


@pytest.mark.parametrize("shape", ["tool-event", "bridged", "merged-question"])
def test_atif_keeps_tool_media_on_the_tool_result(
    tmp_path: pathlib.Path, shape: str
) -> None:
    """A provider moves tool media to a user message linked by `tool_call_id`.

    With no `ToolEvent` (a bridged agent's own tool), only the later model
    input holds the screenshot. Bedrock merges that message with the user's
    next one.
    """
    image = f"data:image/png;base64,{PNG}"
    user = ChatMessageUser(
        content=[ContentText(text="Look."), ContentImage(image=image)]
    )
    call = assistant("calling", [("c1", "screenshot")])
    result: list[Content] = [
        ContentText(text="Screenshot:"),
        ContentImage(image=image),
    ]
    question = [ChatMessageUser(content="What color is it?")]
    sent = tool_result_media_as_user_message(
        [
            user,
            call,
            ChatMessageTool(content=result, tool_call_id="c1"),
            *(question if shape == "merged-question" else []),
        ],
        (ContentImage,),
    )
    if shape == "merged-question":
        sent = collapse_consecutive_user_messages(sent)
    assert isinstance(sent[-1], ChatMessageUser) and sent[-1].tool_call_id == ["c1"]
    events: list[Event] = [
        model_event([user], call),
        *(
            []
            if shape == "bridged"
            else [tool_event("c1", result, function="screenshot")]
        ),
        model_event(sent, assistant("done")),
    ]
    steps = convert(tmp_path, events)["steps"]
    images = [
        (step["source"], part["source"]["path"])
        for step in steps
        for content in [step["message"], *(r["content"] for r in results(step))]
        if isinstance(content, list)
        for part in content
        if part["type"] == "image"
    ]
    path = f"images/{hashlib.sha256(PNG_BYTES).hexdigest()}.png"
    assert images == [("user", path), ("agent", path)]
    [observation] = results(steps[1])
    assert observation["source_call_id"] == "c1"
    assert [(s["source"], s["message"]) for s in steps[2:]] == [
        *([("user", "What color is it?")] if shape == "merged-question" else []),
        ("agent", "done"),
    ]


def test_atif_names_the_model_that_served_a_call(tmp_path: pathlib.Path) -> None:
    pytest.importorskip("aiobotocore")
    from inspect_ai.model._providers.bedrock import (
        ConverseMessage,
        ConverseMessageContent,
        ConverseMetrics,
        ConverseOutput,
        ConverseResponse,
        ConverseUsage,
        model_output_from_response,
    )

    def bedrock_output(model: str, trace: dict[str, Any] | None) -> ModelOutput:
        response = ConverseResponse(
            output=ConverseOutput(
                message=ConverseMessage(
                    role="assistant", content=[ConverseMessageContent(text="hi")]
                )
            ),
            stopReason="end_turn",
            usage=ConverseUsage(inputTokens=3, outputTokens=4, totalTokens=7),
            metrics=ConverseMetrics(latencyMs=1),
            trace=trace,
        )
        return model_output_from_response(model, response, [])

    router = "arn:aws:bedrock:us-east-1:123456789012:default-prompt-router/anthropic.claude:1"
    invoked = "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0"
    fallback = ModelOutput.from_content("claude-opus-4-8", "hi")
    fallback.fallback = ModelFallback(
        model="claude-fable-5", fallback_model="claude-opus-4-8"
    )
    snapshot = ModelOutput.from_content("gpt-4o-2024-08-06", "hi")
    calls = [
        ("anthropic/claude-fable-5", fallback),
        (
            f"bedrock/{router}",
            bedrock_output(router, {"promptRouter": {"invokedModelId": invoked}}),
        ),
        (
            "bedrock/amazon.nova-lite-v1:0",
            bedrock_output("amazon.nova-lite-v1:0", None),
        ),
        ("openai/gpt-4o", snapshot),
        *(
            (requested, ModelOutput.from_content(reported, "hi"))
            for requested, reported, _ in ROUTES
        ),
    ]
    events: list[Event] = [
        ModelEvent(
            model=model,
            input=[USER],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
            output=output,
        )
        for model, output in calls
    ]
    steps = convert(tmp_path, events)["steps"]
    assert [s["model_name"] for s in steps if s["source"] == "agent"] == [
        "anthropic/claude-opus-4-8",
        f"bedrock/{invoked}",
        "bedrock/amazon.nova-lite-v1:0",
        "openai/gpt-4o",
        *(served for _, _, served in ROUTES),
    ]


# requested model, model the response reports, model the step names; from
# the provider cases in tests/model/test_canonical_names.py
ROUTES = [
    (
        "openrouter/openrouter/auto",
        "anthropic/claude-sonnet-4",
        "openrouter/anthropic/claude-sonnet-4",
    ),
    ("openrouter/openai/gpt-4o:free", "openai/gpt-4o", "openrouter/openai/gpt-4o:free"),
    (
        "fireworks/accounts/fireworks/routers/kimi-fast-latest",
        "accounts/fireworks/models/kimi-k3-fast",
        "fireworks/accounts/fireworks/models/kimi-k3-fast",
    ),
    (
        "fireworks/accounts/fireworks/models/kimi-k3",
        "kimi-k3",
        "fireworks/accounts/fireworks/models/kimi-k3",
    ),
    (
        "openai/azure/my-deployment",
        "gpt-4o-mini-2024-07-18",
        "openai/azure/gpt-4o-mini-2024-07-18",
    ),
    ("openai/azure/my-deployment", "my-deployment", "openai/azure/my-deployment"),
    ("anthropic/azure/my-claude", "claude-opus-5-5", "anthropic/azure/claude-opus-5-5"),
    (
        "azureai/my-deployment",
        "gpt-4o-mini-2024-07-18",
        "azureai/gpt-4o-mini-2024-07-18",
    ),
]


@pytest.mark.parametrize(
    "partial,content",
    [
        ("partial output", "partial output\n\nCommand timed out before completing."),
        (None, "Command timed out before completing."),
    ],
    ids=["partial-output", "no-output"],
)
def test_atif_keeps_partial_output_with_a_tool_error(
    tmp_path: pathlib.Path, partial: str | None, content: str
) -> None:
    @tool
    def slow() -> Any:
        async def execute() -> str:
            """Run slowly."""
            raise SandboxTimeoutError("timed out", truncated_output=partial)

        return execute

    call = ModelOutput.for_tool_call
    log = eval(
        Task(
            dataset=[Sample(input="Run it.")],
            solver=[use_tools(slow()), generate()],
        ),
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                call("mockllm/model", "slow", {}),
                ModelOutput.from_content("mockllm/model", "done"),
            ],
        ),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    [path] = write_atif(log.location, str(tmp_path / "out"))
    step = next(s for s in read_trajectory(path)["steps"] if s.get("tool_calls"))
    assert [r["content"] for r in results(step)] == [content]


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


@pytest.mark.parametrize("resumes", [True, False])
def test_atif_compaction_takes_its_role_s_next_call(
    tmp_path: pathlib.Path, resumes: bool
) -> None:
    """Another model role's call between a compaction and its role's next call."""
    summary = ChatMessageUser(content="Summary of earlier work.")
    critique = ChatMessageUser(content="Critique this.")
    events: list[Event] = [
        model_event([SYSTEM, USER], assistant("first"), role="main"),
        CompactionEvent(type="summary", role="main"),
        model_event([critique], assistant("critique"), role="critic"),
    ]
    if resumes:
        events.append(model_event([SYSTEM, summary], assistant("second"), role="main"))
    steps = convert(tmp_path, events)["steps"]
    compaction = next(s for s in steps if s["source"] == "system" and "extra" in s)
    if resumes:
        assert [r["content"] for r in results(compaction)] == [
            "You are helpful.",
            "Summary of earlier work.",
        ]
    else:
        assert compaction["extra"] == {"context_management": {"type": "compaction"}}
    assert "Critique this." in [s["message"] for s in steps if s["source"] == "user"]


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


@pytest.mark.parametrize(
    "windows,output_dir,refused",
    [
        (True, "C:\\exports", True),
        # a local URL is joined natively too
        (True, "file:///C:/exports", True),
        (True, "local://C:/exports", True),
        # a URL destination joins with "/", and POSIX takes "D:run" as a name
        (True, "memory://exports", False),
        (False, "/exports", False),
    ],
)
def test_atif_refuses_a_drive_stem_for_a_local_windows_destination(
    monkeypatch: pytest.MonkeyPatch, windows: bool, output_dir: str, refused: bool
) -> None:
    """A Windows join of a drive stem (`D:run`) to a local directory leaves it."""
    assert ntpath.join("C:\\exports", "D:run") == "D:run"
    monkeypatch.setattr(atif_module, "_WINDOWS", windows)
    if refused:
        with pytest.raises(ValueError, match="drive"):
            atif_dir("s3://bucket/logs/D:run.eval", output_dir)
    else:
        assert atif_dir("s3://bucket/logs/D:run.eval", output_dir).endswith("D:run")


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
