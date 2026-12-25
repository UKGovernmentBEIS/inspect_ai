"""Tests for the MessageEvent transcript event."""

import io
from pathlib import Path
from typing import Literal

import pytest
from rich.console import Console

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.event import Event, MessageEvent
from inspect_ai.log import read_eval_log
from inspect_ai.log._condense import ATTACHMENT_PROTOCOL
from inspect_ai.log._transcript import transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import ToolCall

LONG_CONTENT = "update " * 40


@solver
def _write_events(events: list[Event]) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        for event in events:
            transcript()._event(event)
        return state

    return solve


def _run(
    events: list[Event], tmp_path: Path, log_format: Literal["eval", "json"]
) -> str:
    task = Task(dataset=[Sample(input="x")], solver=_write_events(events))
    log = eval(
        task, model="mockllm/model", log_dir=str(tmp_path), log_format=log_format
    )[0]
    assert log.status == "success"
    return log.location


def _message_events(events: list[Event]) -> list[MessageEvent]:
    return [e for e in events if isinstance(e, MessageEvent)]


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_message_events_round_trip_through_log(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    events: list[Event] = [
        MessageEvent(message=ChatMessageUser(id="m1", content="Any update?")),
        MessageEvent(message=ChatMessageSystem(id="m2", content=LONG_CONTENT)),
        MessageEvent(
            message=ChatMessageTool(
                id="m3", content="42", tool_call_id="call_1", function="add"
            )
        ),
    ]
    location = _run(events, tmp_path, log_format)

    log = read_eval_log(location, resolve_attachments=True)
    assert log.samples
    restored = _message_events(log.samples[0].events)
    assert [e.model_dump() for e in restored] == [e.model_dump() for e in events]


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_long_message_content_becomes_an_attachment(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    event = MessageEvent(message=ChatMessageUser(id="m1", content=LONG_CONTENT))
    location = _run([event], tmp_path, log_format)

    log = read_eval_log(location)
    assert log.samples
    [condensed] = _message_events(log.samples[0].events)
    assert isinstance(condensed.message.content, str)
    assert condensed.message.content.startswith(ATTACHMENT_PROTOCOL)
    assert LONG_CONTENT in log.samples[0].attachments.values()


def _render(event: Event) -> tuple[str, str]:
    from inspect_ai._display.textual.widgets.transcript import render_event

    displays = render_event(event)
    assert displays is not None and len(displays) == 1
    buffer = io.StringIO()
    Console(file=buffer, width=400).print(displays[0].content)
    return displays[0].title, buffer.getvalue()


@pytest.mark.parametrize(
    "message,title,body",
    [
        (
            ChatMessageUser(content="Any update?"),
            "message: user",
            "User\n\nAny update?",
        ),
        (
            ChatMessageTool(content="42", tool_call_id="call_1", function="add"),
            "message: tool",
            "42",
        ),
        (
            ChatMessageAssistant(
                content="Let me look.",
                tool_calls=[
                    ToolCall(id="c1", function="bash", arguments={"cmd": "ls /data"})
                ],
            ),
            "message: assistant",
            "Assistant\n\nLet me look.\n\nbash(cmd='ls /data')",
        ),
    ],
)
def test_message_event_renders_in_tui(
    message: ChatMessage, title: str, body: str
) -> None:
    rendered_title, output = _render(MessageEvent(message=message))
    assert rendered_title == title
    # ignore whitespace: the padding around code blocks depends on whether an
    # eval has already run in this process
    assert output.split() == body.split()
