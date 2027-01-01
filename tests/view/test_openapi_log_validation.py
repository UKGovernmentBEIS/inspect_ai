"""Logs written by Inspect validate against the shipped OpenAPI schema."""

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from inspect_ai import Task, eval
from inspect_ai._util.constants import PKG_PATH
from inspect_ai.dataset import Sample
from inspect_ai.scorer import match
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver, use_tools
from inspect_ai.tool import tool
from inspect_ai.util import subtask

OPENAPI = json.loads((PKG_PATH / "_view" / "inspect-openapi.json").read_text())


def _errors(component: str, instance: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(
        {**OPENAPI, "$ref": f"#/components/schemas/{component}"}
    )
    return [error.message for error in validator.iter_errors(instance)]


@tool
def add():
    async def execute(x: int, y: int) -> int:
        """Add two numbers.

        Args:
            x: First number.
            y: Second number.
        """
        return x + y

    return execute


@subtask
async def returns_none() -> None:
    return None


@solver
def run_subtask() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await returns_none()
        return state

    return solve


@pytest.fixture(scope="module")
def written_log(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The header and first sample exactly as Inspect wrote them to the .eval file."""
    log = eval(
        Task(
            dataset=[Sample(input="What is 1 + 1?", target="2")],
            solver=[use_tools(add()), run_subtask(), generate()],
            scorer=match(),
            sandbox="local",
        ),
        model="mockllm/model",
        log_dir=str(tmp_path_factory.mktemp("logs")),
        display="none",
    )[0]
    with zipfile.ZipFile(Path(log.location)) as archive:
        sample_name = next(n for n in archive.namelist() if n.startswith("samples/"))
        return {
            "header": json.loads(archive.read("header.json")),
            "sample": json.loads(archive.read(sample_name)),
        }


def _event(written_log: dict[str, Any], event_type: str) -> dict[str, Any]:
    return next(e for e in written_log["sample"]["events"] if e["event"] == event_type)


def test_tool_parameters_validate(written_log: dict[str, Any]) -> None:
    """Tool parameters without a default are written without `default`."""
    event = _event(written_log, "model")
    assert "default" not in event["tools"][0]["parameters"]["properties"]["x"]
    assert _errors("ModelEvent", event) == []


def test_sandbox_without_config_validates(written_log: dict[str, Any]) -> None:
    """A sandbox spec without config is written without `config`."""
    sandbox = written_log["header"]["eval"]["sandbox"]
    assert "config" not in sandbox
    assert _errors("SandboxEnvironmentSpec", sandbox) == []


def test_subtask_returning_none_validates(written_log: dict[str, Any]) -> None:
    """A subtask that returns None is written without `result`."""
    event = _event(written_log, "subtask")
    assert "result" not in event
    assert _errors("SubtaskEvent", event) == []
