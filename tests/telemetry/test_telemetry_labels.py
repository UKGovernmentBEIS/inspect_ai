from typing import Any

import pytest
import yaml

from inspect_ai._telemetry._context import ExecContext
from inspect_ai._telemetry._labels import sample_container_labels
from inspect_ai.util import ExecResult
from inspect_ai.util._sandbox.docker import compose as compose_module
from inspect_ai.util._sandbox.docker.compose import compose_up
from inspect_ai.util._sandbox.docker.util import ComposeProject


def context(sample_uuid: str | None, run_id: str | None = "run-id") -> ExecContext:
    return ExecContext(
        sample_uuid=sample_uuid,
        eval_id="eval-id" if sample_uuid else None,
        run_id=run_id if sample_uuid else None,
        epoch=3 if sample_uuid else None,
        span_id=None,
        agent_span_id=None,
    )


def test_labels_identify_the_sample_run() -> None:
    assert sample_container_labels(context("sample-uuid")) == {
        "inspect.sample_uuid": "sample-uuid",
        "inspect.eval_id": "eval-id",
        "inspect.run_id": "run-id",
        "inspect.epoch": "3",
    }


def test_unknown_ids_are_left_out() -> None:
    assert sample_container_labels(context(None)) == {}
    assert "inspect.run_id" not in sample_container_labels(
        context("sample-uuid", run_id=None)
    )


class Calls:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    async def compose_command(
        self, command: list[str], **kwargs: Any
    ) -> ExecResult[str]:
        self.calls.append((command, kwargs))
        return ExecResult(success=True, returncode=0, stdout="", stderr="")


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    calls = Calls()
    monkeypatch.setattr(compose_module, "compose_command", calls.compose_command)
    return calls


def project(labels: dict[str, str] | None) -> ComposeProject:
    return ComposeProject(
        name="proj",
        config="/work/compose.yaml",
        sample_id=1,
        epoch=1,
        env=None,
        labels=labels,
    )


async def test_up_adds_labels_to_all_services_from_stdin(calls: Calls) -> None:
    labels = {"inspect.sample_uuid": "sample-uuid", "inspect.epoch": "1"}
    await compose_up(project(labels), {"default": {}, "helper": {}})
    ((command, kwargs),) = calls.calls
    assert command[:3] == ["-f", "-", "up"]
    assert yaml.safe_load(kwargs["input"]) == {
        "services": {"default": {"labels": labels}, "helper": {"labels": labels}}
    }


async def test_up_without_labels_is_unchanged(calls: Calls) -> None:
    await compose_up(project(None), {"default": {}})
    ((command, kwargs),) = calls.calls
    assert command[0] == "up"
    assert kwargs["input"] is None
