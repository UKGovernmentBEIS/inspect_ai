"""Names and attributes of the OTel spans, span events and log records made from Inspect events.

These functions don't import OTel, so they work without the `telemetry` extra.
Names follow the OTel GenAI semantic conventions (Development status) where
they apply, and use the `inspect.` prefix otherwise.
"""

import json
import os
from collections.abc import Mapping
from typing import Literal, NamedTuple, TypeAlias

from pydantic_core import to_jsonable_python

from inspect_ai._telemetry._event_metadata import EXEC_MARKER_KEY, HOST_PID_KEY
from inspect_ai.event._anchor import AnchorEvent
from inspect_ai.event._approval import ApprovalEvent
from inspect_ai.event._branch import BranchEvent
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.event._communication import CommunicationEvent
from inspect_ai.event._compaction import CompactionEvent
from inspect_ai.event._error import ErrorEvent
from inspect_ai.event._event import Event
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._input import InputEvent
from inspect_ai.event._interrupt import InterruptEvent
from inspect_ai.event._logger import LoggerEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._review import ReviewEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._sample_limit import SampleLimitEvent
from inspect_ai.event._sandbox import SandboxEvent
from inspect_ai.event._score import ScoreEvent
from inspect_ai.event._score_edit import ScoreEditEvent
from inspect_ai.event._sentinel import SentinelEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._state import StateEvent
from inspect_ai.event._step import StepEvent
from inspect_ai.event._store import StoreEvent
from inspect_ai.event._subtask import SubtaskEvent
from inspect_ai.event._swarm import SwarmEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
)
from inspect_ai.util._span import AGENT_SPAN_TYPE

AttributeValue: TypeAlias = str | bool | int | float | list[str]
Attributes: TypeAlias = dict[str, AttributeValue]

CAPTURE_CONTENT_ENV = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT"

SAMPLE_SPAN_NAME = "inspect.sample"
SAMPLE_START_EVENT = "inspect.sample.start"
SPAN_START_EVENT = "inspect.span.start"
TOOL_CALL_EVENT = "inspect.tool.call"
EVALUATION_EVENT = "gen_ai.evaluation.result"
SAMPLE_LIMIT_EVENT = "inspect.sample.limit"

TOOL_SPAN_TYPE = "tool"

EventHandling = Literal["span", "span_event", "log_record", "sample_span", "skipped"]
"""How the exporter handles an event type.

`span` events start or end spans, `span_event` events are added to the
enclosing span (or the sample's span), `log_record` events become log records,
and `sample_span` events change the sample's span.
"""

_EVENT_HANDLING: dict[type[Event], EventHandling] = {
    SpanBeginEvent: "span",
    SpanEndEvent: "span",
    ModelEvent: "span",
    SandboxEvent: "span_event",
    SampleLimitEvent: "span_event",
    ToolEvent: "log_record",
    ScoreEvent: "log_record",
    ErrorEvent: "sample_span",
    # Recorded before the hooks' event stream starts, so hooks never receive it.
    SampleInitEvent: "skipped",
    # State and store changes are content, and large.
    StateEvent: "skipped",
    StoreEvent: "skipped",
    # Replay and branching bookkeeping.
    AnchorEvent: "skipped",
    BranchEvent: "skipped",
    CheckpointEvent: "skipped",
    # Not needed for the prototype; candidates for span events later.
    ApprovalEvent: "skipped",
    ReviewEvent: "skipped",
    SentinelEvent: "skipped",
    CommunicationEvent: "skipped",
    SwarmEvent: "skipped",
    CompactionEvent: "skipped",
    InterruptEvent: "skipped",
    # Interactive input, logging and free-form data.
    InputEvent: "skipped",
    LoggerEvent: "skipped",
    InfoEvent: "skipped",
    # Edits happen after the sample run, outside its trace.
    ScoreEditEvent: "skipped",
    # Deprecated; spans replace steps and subtasks.
    StepEvent: "skipped",
    SubtaskEvent: "skipped",
}


class SpanInfo(NamedTuple):
    """An Inspect span, from its `SpanBeginEvent`."""

    id: str
    parent_id: str | None
    name: str
    type: str | None


class SampleIds(NamedTuple):
    """Inspect IDs of a sample run."""

    sample_uuid: str
    eval_id: str
    run_id: str
    eval_set_id: str | None
    sample_id: str | int | None
    epoch: int | None
    task_name: str | None


def capture_content() -> bool:
    """Whether `OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT` is `true`.

    Content means messages, tool arguments and results, commands and score
    explanations. Read on each call.
    """
    return os.environ.get(CAPTURE_CONTENT_ENV, "").lower() == "true"


def nearest_agent_span_id(
    span_id: str | None, spans: Mapping[str, SpanInfo]
) -> str | None:
    """Return the ID of the nearest agent span at or above a span, if any.

    Args:
        span_id: The span to start from.
        spans: Known spans by ID.
    """
    seen: set[str] = set()
    while span_id is not None and span_id in spans and span_id not in seen:
        seen.add(span_id)
        span = spans[span_id]
        if span.type == AGENT_SPAN_TYPE:
            return span.id
        span_id = span.parent_id
    return None


def common_attributes(ids: SampleIds, agent_span_id: str | None) -> Attributes:
    """Return the IDs copied onto all spans and log records.

    Args:
        ids: The sample run's IDs.
        agent_span_id: ID of the nearest agent span, if any.
    """
    attributes: Attributes = {
        "inspect.sample.uuid": ids.sample_uuid,
        "inspect.eval.id": ids.eval_id,
    }
    if ids.epoch is not None:
        attributes["inspect.epoch"] = ids.epoch
    if agent_span_id is not None:
        attributes["inspect.agent.span_id"] = agent_span_id
    return attributes


def sample_attributes(ids: SampleIds) -> Attributes:
    """Return the attributes of a sample run's span.

    Args:
        ids: The sample run's IDs.
    """
    attributes = common_attributes(ids, None)
    attributes["inspect.run.id"] = ids.run_id
    if ids.eval_set_id is not None:
        attributes["inspect.eval_set.id"] = ids.eval_set_id
    if ids.sample_id is not None:
        attributes["inspect.sample.id"] = str(ids.sample_id)
    if ids.task_name is not None:
        attributes["inspect.task.name"] = ids.task_name
    return attributes


def span_name(span: SpanInfo) -> str:
    """Return the OTel span name for an Inspect span.

    Args:
        span: The Inspect span.
    """
    if span.type == AGENT_SPAN_TYPE:
        return f"invoke_agent {span.name}"
    if span.type == TOOL_SPAN_TYPE:
        return f"execute_tool {span.name}"
    return span.name


def span_attributes(span: SpanInfo, parent_agent_span_id: str | None) -> Attributes:
    """Return the attributes of an Inspect span, without the common ones.

    Args:
        span: The Inspect span.
        parent_agent_span_id: For an agent span, the nearest agent span above it.
    """
    attributes: Attributes = {"inspect.span.id": span.id}
    if span.type is not None:
        attributes["inspect.span.type"] = span.type
    if span.parent_id is not None:
        attributes["inspect.span.parent_id"] = span.parent_id
    if span.type == AGENT_SPAN_TYPE:
        attributes["gen_ai.operation.name"] = "invoke_agent"
        attributes["gen_ai.agent.name"] = span.name
        if parent_agent_span_id is not None:
            attributes["inspect.agent.parent_span_id"] = parent_agent_span_id
    elif span.type == TOOL_SPAN_TYPE:
        attributes["gen_ai.operation.name"] = "execute_tool"
        attributes["gen_ai.tool.name"] = span.name
    return attributes


def span_start_attributes(
    span: SpanInfo, parent_agent_span_id: str | None
) -> Attributes:
    """Return the attributes of the log record emitted when a span starts.

    Args:
        span: The Inspect span.
        parent_agent_span_id: For an agent span, the nearest agent span above it.
    """
    attributes = span_attributes(span, parent_agent_span_id)
    attributes["inspect.span.name"] = span.name
    return attributes


def model_span_name(event: ModelEvent) -> str:
    """Return the name of a model call's span (`chat <model>`).

    Args:
        event: The model call.
    """
    return f"chat {_request_model(event.model)}"


def model_attributes(event: ModelEvent, content: bool) -> Attributes:
    """Return the attributes of a model call's span.

    Args:
        event: The model call.
        content: Whether to include the input and output messages.
    """
    provider, _, _ = event.model.partition("/")
    attributes: Attributes = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": provider,
        "gen_ai.request.model": _request_model(event.model),
        "inspect.model.name": event.model,
    }
    if event.role is not None:
        attributes["inspect.model.role"] = event.role
    if event.cache is not None:
        attributes["inspect.model.cache"] = event.cache
    config = event.config
    if config.temperature is not None:
        attributes["gen_ai.request.temperature"] = config.temperature
    if config.top_p is not None:
        attributes["gen_ai.request.top_p"] = config.top_p
    if config.max_tokens is not None:
        attributes["gen_ai.request.max_tokens"] = config.max_tokens
    output = event.output
    if output.model:
        attributes["gen_ai.response.model"] = output.model
    if output.response_id:
        attributes["gen_ai.response.id"] = output.response_id
    if output.choices:
        attributes["gen_ai.response.finish_reasons"] = [
            choice.stop_reason for choice in output.choices
        ]
    if output.usage is not None:
        usage = output.usage
        attributes["gen_ai.usage.input_tokens"] = usage.input_tokens
        attributes["gen_ai.usage.output_tokens"] = usage.output_tokens
        if usage.input_tokens_cache_read is not None:
            attributes["gen_ai.usage.cache_read.input_tokens"] = (
                usage.input_tokens_cache_read
            )
        if usage.input_tokens_cache_write is not None:
            attributes["gen_ai.usage.cache_creation.input_tokens"] = (
                usage.input_tokens_cache_write
            )
    if event.error is not None:
        attributes["error.type"] = "_OTHER"
    if content:
        attributes["gen_ai.input.messages"] = _json(
            [_message_parts(message) for message in event.input]
        )
        attributes["gen_ai.output.messages"] = _json(
            [
                {**_message_parts(choice.message), "finish_reason": choice.stop_reason}
                for choice in output.choices
            ]
        )
    return attributes


def tool_call_attributes(event: ToolEvent, content: bool) -> Attributes:
    """Return the attributes of a tool call's log record, without the common ones.

    Args:
        event: The completed tool call.
        content: Whether to include the arguments, result and error message.
    """
    attributes: Attributes = {
        "gen_ai.tool.name": event.function,
        "gen_ai.tool.call.id": event.id,
    }
    if event.span_id is not None:
        attributes["inspect.span.id"] = event.span_id
    if event.error is not None:
        attributes["error.type"] = event.error.type
    if event.failed:
        attributes["inspect.tool.failed"] = True
    if event.agent is not None:
        attributes["inspect.tool.agent"] = event.agent
    if event.agent_span_id is not None:
        attributes["inspect.tool.agent_span_id"] = event.agent_span_id
    if content:
        attributes["gen_ai.tool.call.arguments"] = _json(event.arguments)
        attributes["gen_ai.tool.call.result"] = (
            event.result if isinstance(event.result, str) else _json(event.result)
        )
        if event.error is not None:
            attributes["inspect.tool.error.message"] = event.error.message
    return attributes


def sandbox_event_name(event: SandboxEvent) -> str:
    """Return the span event name for a sandbox action (`inspect.sandbox.<action>`).

    Args:
        event: The sandbox action.
    """
    return f"inspect.sandbox.{event.action}"


def sandbox_attributes(event: SandboxEvent, content: bool) -> Attributes:
    """Return the attributes of a sandbox action's span event, without the common ones.

    The exec marker and host PID are present only when `INSPECT_AGENT_TELEMETRY`
    put them in the event's metadata.

    Args:
        event: The sandbox action.
        content: Whether to include the command line.
    """
    attributes: Attributes = {}
    if event.span_id is not None:
        attributes["inspect.span.id"] = event.span_id
    if event.result is not None:
        attributes["process.exit.code"] = event.result
    if event.file is not None:
        attributes["file.path"] = event.file
    metadata = event.metadata or {}
    marker = metadata.get(EXEC_MARKER_KEY)
    if isinstance(marker, str):
        attributes["inspect.exec.marker"] = marker
    host_pid = metadata.get(HOST_PID_KEY)
    if isinstance(host_pid, int):
        attributes["inspect.exec.host_pid"] = host_pid
    if content and event.cmd is not None:
        attributes["process.command_line"] = event.cmd
    return attributes


def score_attributes(event: ScoreEvent, content: bool) -> Attributes:
    """Return the attributes of a score's `gen_ai.evaluation.result` log record.

    Args:
        event: The score.
        content: Whether to include the explanation.
    """
    attributes: Attributes = {}
    if event.scorer is not None:
        attributes["gen_ai.evaluation.name"] = event.scorer
    value = event.score.value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        attributes["gen_ai.evaluation.score.value"] = float(value)
    else:
        attributes["gen_ai.evaluation.score.label"] = (
            value if isinstance(value, str) else _json(value)
        )
    if event.intermediate:
        attributes["inspect.score.intermediate"] = True
    if content and event.score.explanation is not None:
        attributes["gen_ai.evaluation.explanation"] = event.score.explanation
    return attributes


def sample_limit_attributes(event: SampleLimitEvent) -> Attributes:
    """Return the attributes of a sample limit's span event.

    Args:
        event: The limit that was reached.
    """
    attributes: Attributes = {
        "inspect.limit.type": event.type,
        "inspect.limit.message": event.message,
    }
    if event.limit is not None:
        attributes["inspect.limit.value"] = event.limit
    return attributes


def _request_model(model: str) -> str:
    # Inspect model names start with the provider, e.g. `openai/gpt-4o`.
    _, _, name = model.partition("/")
    return name or model


def _message_parts(message: ChatMessage) -> dict[str, object]:
    # The GenAI conventions' message format: a role and a list of typed parts.
    parts: list[dict[str, object]] = []
    if isinstance(message, ChatMessageTool):
        parts.append(
            {
                "type": "tool_call_response",
                "id": message.tool_call_id,
                "response": message.text,
            }
        )
    else:
        if message.text:
            parts.append({"type": "text", "content": message.text})
        if isinstance(message, ChatMessageAssistant):
            for call in message.tool_calls or []:
                parts.append(
                    {
                        "type": "tool_call",
                        "id": call.id,
                        "name": call.function,
                        "arguments": call.arguments,
                    }
                )
    return {"role": message.role, "parts": parts}


def _json(value: object) -> str:
    return json.dumps(to_jsonable_python(value, fallback=str))
