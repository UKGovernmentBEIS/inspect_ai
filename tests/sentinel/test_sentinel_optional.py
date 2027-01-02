import sys
from pathlib import Path
from typing import Any

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.event import SentinelEvent, SentinelFetch
from inspect_ai.log import (
    EvalLog,
    SentinelEndpointConfig,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import Tool, tool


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


def _eval_with_tool_calls(**kwargs: Any) -> EvalLog:
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call("mockllm/model", "addition", {"x": 1, "y": 2}),
            ModelOutput.from_content("mockllm/model", content="3"),
        ],
        memoize=False,
    )
    task = Task(
        dataset=[Sample(input="What is 1 + 2?")],
        solver=[use_tools(addition()), generate()],
    )
    return eval(task, model=model, display="none", **kwargs)[0]


def test_eval_with_tool_calls_runs_without_inspect_sentinel() -> None:
    assert sys.modules["inspect_sentinel"] is None
    log = _eval_with_tool_calls()
    assert log.status == "success", log.error
    assert log.samples is not None
    assert [m.text for m in log.samples[0].messages if m.role == "tool"] == ["3"]


def test_an_event_round_trips_its_fetches_without_inspect_sentinel() -> None:
    assert sys.modules["inspect_sentinel"] is None
    event = SentinelEvent(
        factory="f",
        path="p",
        function="check",
        step_id="s",
        conversation="c",
        stage="tool_call",
        kind="observation",
        status="reported",
        suspicion=0.5,
        fetches=[
            SentinelFetch(
                endpoint="classifier", method="POST", status=200, attempts=2, time=0.25
            ),
            SentinelFetch(
                endpoint="siem", method="POST", error="timeout", attempts=1, time=5.0
            ),
        ],
    )
    read = SentinelEvent.model_validate_json(event.model_dump_json())
    assert read.fetches == event.fetches
    assert read.fetches is not None
    assert read.fetches[1].model_dump() == {
        "endpoint": "siem",
        "method": "POST",
        "status": None,
        "error": "timeout",
        "attempts": 1,
        "time": 5.0,
    }
    written_before = event.model_dump(mode="json", exclude={"fetches"})
    assert SentinelEvent.model_validate(written_before).fetches is None


def test_a_log_round_trips_its_endpoints_without_inspect_sentinel(
    tmp_path: Path,
) -> None:
    assert sys.modules["inspect_sentinel"] is None
    log = _eval_with_tool_calls(log_dir=str(tmp_path))
    assert log.status == "success", log.error
    assert read_eval_log(log.location).eval.sentinel_endpoints is None

    endpoints = {
        "siem": SentinelEndpointConfig(
            url="https://siem.test/events?k=${SIEM_KEY}",
            methods=["POST"],
            timeout=5,
            max_retries=2,
            idempotent=True,
            headers=["authorization"],
        )
    }
    log.eval.sentinel_endpoints = endpoints
    write_eval_log(log)
    assert read_eval_log(log.location).eval.sentinel_endpoints == endpoints
    assert (
        read_eval_log(log.location, header_only=True).eval.sentinel_endpoints
        == endpoints
    )
