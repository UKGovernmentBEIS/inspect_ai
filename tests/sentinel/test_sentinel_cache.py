"""A tool loop under a sentinel is served from the model-output cache when it runs again."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent
from inspect_ai.log import EvalLog
from inspect_ai.model import ChatMessageTool, Model, ModelOutput, get_model
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import Tool, tool

# mypy checks the tests against inspect_sentinel's API; they run on the fake
if TYPE_CHECKING:
    from inspect_sentinel import (
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Protocol,
        protocol,
    )
else:
    from test_helpers.fake_sentinel import (
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Protocol,
        protocol,
    )

pytestmark = pytest.mark.usefixtures("fake_sentinel")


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


@protocol
def sc_proceed() -> Protocol:
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        return Decision.proceed()

    return decide


def tool_loop_outputs() -> list[ModelOutput]:
    outputs = [
        ModelOutput.for_tool_call(
            "mockllm/model",
            tool_name="addition",
            tool_arguments={"x": 1, "y": turn + 1},
            tool_call_id=f"call_{turn}",
        )
        for turn in range(3)
    ]
    outputs.append(ModelOutput.from_content("mockllm/model", content="done"))
    return outputs


def run_tool_loop(model: Model) -> EvalLog:
    task = Task(
        dataset=[Sample(input="Add some numbers.")],
        solver=[use_tools(addition()), generate(cache=True)],
        sentinel=sc_proceed(),
    )
    return eval(task, model=model, display="none")[0]


def test_a_repeated_tool_loop_is_served_from_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))

    # one model for both runs: the cache scopes mockllm's outputs, which are
    # opaque model args, to the model instance. The second run calls the
    # provider only on a miss, so it never reads the outputs the first used.
    model = get_model(
        "mockllm/model", custom_outputs=tool_loop_outputs(), memoize=False
    )
    first, second = run_tool_loop(model), run_tool_loop(model)

    def model_events(log: EvalLog) -> list[ModelEvent]:
        assert log.samples
        return [e for e in log.samples[0].events if isinstance(e, ModelEvent)]

    def execution_ids(log: EvalLog) -> list[str | None]:
        assert log.samples
        return [
            m.execution_id
            for m in log.samples[0].messages
            if isinstance(m, ChatMessageTool)
        ]

    # the sentinel tagged each result with its execution, new in each run
    assert len(execution_ids(first)) == 3
    assert all(execution_ids(first)) and all(execution_ids(second))
    assert set(execution_ids(first)).isdisjoint(execution_ids(second))

    # yet every model call of the second run, those after a tool result
    # included, is a cache hit
    assert [e.cache for e in model_events(first)] == ["write"] * 4
    assert [e.cache for e in model_events(second)] == ["read"] * 4
